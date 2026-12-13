"""トークン量の受け口と集計の単体テスト (設計書 §6.5)。作り物の OTLP を使う。"""

import asyncio
import datetime
import json
import shutil
import sqlite3
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_dashboard import Base, server  # noqa: E402
import ingest  # noqa: E402
import usage_db  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

KEY = "k" * 32


def payload(session="s1", value=10, kind="output", at=None, model="m", source="main", temporality=1, cost=None):
    at = time.time() if at is None else at

    def metric(name, number, **attrs):
        attrs = {"session.id": session, "model": model, "query_source": source, "user.email": "secret@example.invalid", **attrs}
        return {"name": name, "sum": {"aggregationTemporality": temporality, "dataPoints": [{
            **number, "timeUnixNano": str(int(at * 1e9)),
            "attributes": [{"key": k, "value": {"stringValue": v}} for k, v in attrs.items()]}]}}

    metrics = [metric("claude_code.token.usage", {"asInt": str(value)}, type=kind)]
    if cost is not None:
        metrics.append(metric("claude_code.cost.usage", {"asDouble": cost}))
    metrics.append({"name": "claude_code.session.count", "sum": {"dataPoints": []}})
    return {"resourceMetrics": [{"scopeMetrics": [{"metrics": metrics}]}]}


class Ingest(Base):
    def setUp(self):
        super().setUp()
        self.sessions = self.w / "run/agent-devkit/sessions"
        self.sessions.mkdir()

    def client(self):
        return TestClient(ingest.create_app(KEY), base_url="http://127.0.0.1")

    def post(self, c, body, key=KEY, **kw):
        return c.post("/v1/metrics", json=body, headers={"Authorization": f"Bearer {key}"}, **kw).status_code

    def session(self, sid, cwd):
        (self.sessions / f"{sid}.json").write_text(json.dumps({"session_id": sid, "cwd": str(cwd), "state": "ended"}))

    def rows(self):
        with sqlite3.connect(usage_db.db_file()) as db:
            return db.execute("SELECT session, repo, kind, value FROM usage ORDER BY 1, 2, 3").fetchall()

    def test_rejects(self):
        with self.client() as c:
            self.assertEqual(c.post("/v1/metrics", json=payload()).status_code, 401)
            self.assertEqual(self.post(c, payload(), key="x"), 401)
            for body in ([], {"resourceMetrics": 1}, {"resourceMetrics": [{"scopeMetrics": [{"metrics": [1]}]}]}):
                self.assertEqual(self.post(c, body), 400)
            big = c.post("/v1/metrics", content=b"x" * (ingest.MAX_BODY + 1), headers={"Authorization": f"Bearer {KEY}"})
            self.assertEqual(big.status_code, 413)
            self.assertEqual(self.post(c, payload(temporality=2)), 200)  # 累積は足さない
            self.assertEqual(self.post(c, payload(session="../x")), 200)
            self.assertEqual(self.post(c, payload(value=-5)), 200)
            self.assertEqual(self.post(c, payload(value=10**300)), 200)
            deep = c.post("/v1/metrics", content=b"[" * 100000, headers={"Authorization": f"Bearer {KEY}"})
            self.assertEqual(deep.status_code, 400)
            self.assertEqual(self.rows(), [])
        with self.assertRaises(ValueError):
            ingest.create_app("")

    def test_adds_once_and_keeps_no_personal_data(self):
        r = self.repo()
        self.session("s1", r)
        first = payload(value=10, cost=0.5)
        with self.client() as c:
            self.post(c, first)
            self.post(c, first)  # 再送
            self.post(c, payload(value=5, at=time.time() + 0.001))
            self.assertEqual(self.rows(), [("s1", str(r), "cost", 0.5), ("s1", str(r), "output", 15.0)])
        for f in usage_db.db_file().parent.iterdir():
            self.assertNotIn(b"secret@", f.read_bytes())
        self.assertEqual(usage_db.db_file().stat().st_mode & 0o777, 0o600)

    def test_worktree_and_moving_session(self):
        a, b, wt = self.repo("a"), self.repo("b"), self.w / "wt"
        self.git(a, "worktree", "add", "-q", "-b", "x", str(wt))
        with self.client() as c:
            self.session("s1", wt)
            self.post(c, payload(value=1))
            shutil.rmtree(wt)
            self.session("s1", b)
            self.post(c, payload(value=2))
        self.assertEqual(self.rows(), [("s1", str(a), "output", 1.0), ("s1", str(b), "output", 2.0)])

    def test_registered_subdirectories_and_hidden_worktree(self):
        mono, a, wt, inner = self.repo("mono"), self.repo("a"), self.w / "wt", self.w / "a/inner"
        for d in ("app", "api", "secret"):
            (mono / d / "src").mkdir(parents=True)
        self.git(a, "worktree", "add", "-q", "-b", "x", str(wt))
        self.git(a, "worktree", "add", "-q", "-b", "y", str(inner))
        self.projects("".join(f'[[project]]\nname="{n}"\npath="{p}"\ndashboard={show}\n' for n, p, show in (
            ("APP", mono / "app", "true"), ("API", mono / "api", "true"), ("SECRET", mono / "secret", "false"),
            ("A", a, "true"), ("WT", wt, "false"))))
        self.command("agent-devkit-hud", "[]")
        where = {"s1": mono / "app/src", "s2": mono / "api", "s3": mono / "secret/src", "s4": wt, "s5": inner, "s6": mono}
        with self.client() as c:
            for i, (sid, cwd) in enumerate(where.items()):
                self.session(sid, cwd)
                self.post(c, payload(session=sid, cost=float(2**i)))

        async def go():
            hub = server.Hub()
            await hub.refresh()
            return hub.payload["tokens"]["periods"]["1"]["projects"]

        # s6 (登録していない根) は、エージェントの一覧と同じく、その repo の先に書いたプロジェクトになる
        self.assertEqual({p["name"]: p["cost"] for p in asyncio.run(go())}, {"APP": 1 + 32, "API": 2, "A": 16, "その他": 4 + 8})

    def test_git_failure_is_retried(self):
        r = self.repo()
        wt = self.w / "wt"
        self.git(r, "worktree", "add", "-q", "-b", "x", str(wt))
        self.session("s1", wt)

        async def go():
            i = ingest.Ingest()
            with mock.patch.object(ingest.collect, "git", side_effect=ingest.collect.CollectError):
                await i.receive(json.dumps(payload(value=1)).encode())
            await i.tick()
            i.db.close()

        asyncio.run(go())
        self.assertEqual(self.rows(), [("s1", str(r), "output", 1.0)])

    def test_concurrent_resend(self):
        async def go():
            i = ingest.Ingest()
            raw = json.dumps(payload(value=3)).encode()
            await asyncio.gather(*(i.receive(raw) for _ in range(20)), *(i.tick() for _ in range(5)))
            i.db.close()
            self.assertEqual(usage_db.report(lambda _: "x")["periods"]["1"]["output"], 3)  # 受け口が止まっていても読める

        asyncio.run(go())

    def test_late_session(self):
        r = self.repo()

        async def go():
            i = ingest.Ingest()
            await i.receive(json.dumps(payload(value=1)).encode())
            await i.tick()
            self.assertEqual(self.rows(), [("s1", "", "output", 1.0)])
            self.session("s1", r)
            await i.receive(json.dumps(payload(value=2)).encode())
            await i.tick()
            i.db.close()

        asyncio.run(go())
        self.assertEqual(self.rows(), [("s1", str(r), "output", 3.0)])


class Report(Base):
    def test_none(self):
        self.assertIsNone(usage_db.report(str))

    def test_report(self):
        now = datetime.datetime(2026, 5, 20, 12).timestamp()
        db = usage_db.open_rw()
        rows = [("2026-05-20", "s", "m1", "main", "cost", 1.0), ("2026-05-20", "s", "m1", "main", "output", 7.0),
                ("2026-05-14", "s", "m2", "subagent", "cost", 2.0), ("2026-05-13", "s", "m2", "main", "cost", 4.0),
                ("2026-04-01", "s", "m2", "main", "cost", 100.0)]
        usage_db.add(db, "h", rows, {"s": "/r/p"}, now)
        usage_db.add(db, "h2", [("2026-05-20", "t", "m1", "main", "cost", 0.5)], {}, now)
        db.close()
        got = usage_db.report(lambda repo: {"/r/p": "p", "": "不明"}[repo], now)
        self.assertEqual([got["periods"][k]["cost"] for k in ("1", "7", "30")], [1.5, 3.5, 7.5])
        self.assertEqual(got["periods"]["1"]["output"], 7)
        self.assertEqual([(p["name"], p["cost"]) for p in got["periods"]["7"]["projects"]], [("p", 3.0), ("不明", 0.5)])
        self.assertEqual([(p["name"], p["cost"]) for p in got["periods"]["7"]["sources"]], [("subagent", 2.0), ("main", 1.5)])
        self.assertEqual((len(got["days"]), got["days"][-1]["name"], got["days"][-1]["cost"], got["days"][0]["cost"]),
                         (14, "2026-05-20", 1.5, 0))
        self.assertNotIn("/r/p", json.dumps(got))

    def test_gaps(self):
        f = usage_db.find_gaps
        self.assertEqual(f([], 0), [])
        self.assertEqual(f([(0, 1000, 0), (2000, 3000, 0)], 3010), [{"start": 1000, "end": 2000}])
        self.assertEqual(f([(0, 1000, 0), (1050, 3000, 0)], 3010), [])
        self.assertEqual(f([(0, 1000, 0), (9000, 9500, 8990)], 9510), [])  # 電源が切れていた間は除く
        self.assertEqual(f([(0, 1000, 0)], 5000), [{"start": 1000, "end": None}])

    def test_hidden_project_is_other(self):
        shown, secret = self.repo("shown"), self.repo("secret")
        self.projects(f'[[project]]\nname="shown"\npath="{shown}"\n[[project]]\nname="secret"\npath="{secret}"\ndashboard=false\n')
        self.command("agent-devkit-hud", "[]")
        db = usage_db.open_rw()
        today = datetime.date.today().isoformat()
        usage_db.add(db, "h", [(today, s, "m", "main", "cost", v) for s, v in (("a", 2.0), ("b", 1.0), ("c", 0.5))],
                     {"a": str(shown), "b": str(secret)}, time.time())
        db.close()

        async def go():
            hub = server.Hub()
            await hub.refresh()
            return hub.payload["tokens"]

        got = asyncio.run(go())
        self.assertEqual([p["name"] for p in got["periods"]["1"]["projects"]], ["shown", "その他", "不明"])


if __name__ == "__main__":
    unittest.main()
