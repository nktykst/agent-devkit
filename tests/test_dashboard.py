"""dashboard/ の単体テスト (設計書 §6.5)。作り物のデータを使う。

python -m unittest tests/test_dashboard.py   (fastapi、httpx、git が要る)
"""

import asyncio
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "dashboard"))
import collect  # noqa: E402
import server  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.w = Path(os.path.realpath(tmp.name))
        self.bin = self.w / "bin"
        for d in ("bin", "run/agent-devkit", "config/agent-devkit", "state/agent-devkit/verify"):
            (self.w / d).mkdir(parents=True)
        env = {
            "HOME": str(self.w),
            "XDG_RUNTIME_DIR": str(self.w / "run"),
            "XDG_CONFIG_HOME": str(self.w / "config"),
            "XDG_STATE_HOME": str(self.w / "state"),
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            **{f"GIT_{r}_{k}": v for r in ("AUTHOR", "COMMITTER") for k, v in (("NAME", "t"), ("EMAIL", "t@example.invalid"))},
        }
        patch = mock.patch.dict(os.environ, env)
        patch.start()
        self.addCleanup(patch.stop)

    def command(self, name, output, code=0):
        out = self.w / f"{name}.out"
        out.write_text(output)
        f = self.bin / name
        f.write_text(f"#!/bin/sh\ncat '{out}'\nexit {code}\n")
        f.chmod(0o755)

    def repo(self, name="proj"):
        r = self.w / name
        r.mkdir()
        self.git(r, "init", "-q", "-b", "main")
        self.git(r, "commit", "-q", "--allow-empty", "-m", "最初")
        return r

    def git(self, cwd, *args):
        subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True)

    def projects(self, text):
        (self.w / "config/agent-devkit/projects.toml").write_text(text)

    def verify(self, root, *lines):
        name = hashlib.sha256(str(root).encode()).hexdigest()[:16]
        (self.w / "state/agent-devkit/verify" / f"{name}.jsonl").write_text("\n".join(lines) + "\n")


class Projects(Base):
    def test_list(self):
        self.assertEqual(collect.load_projects(), [])
        self.projects('[[project]]\nname="a"\npath="~/a"\n[[project]]\nname="b"\npath="~/b"\ndashboard=false\n')
        self.assertEqual(collect.load_projects(), [{"name": "a", "path": str(self.w / "a")}])
        self.projects("[[project")
        with self.assertRaises(collect.CollectError):
            collect.load_projects()

    def test_worktrees_and_verify(self):
        r = self.repo()
        wt = self.w / "wt"
        self.git(r, "worktree", "add", "-q", "-b", "feat/x", str(wt))
        (wt / "new").write_text("x")
        record = {"time": "2026-01-01T00:00:00Z", "ok": False, "consecutive_fails": 2, "root": str(wt), "session": "s"}
        self.verify(wt, json.dumps({**record, "ok": True, "consecutive_fails": 0}), '{"壊れた', json.dumps(record))
        info = asyncio.run(collect.project_info({"name": "proj", "path": str(r)}))
        shown = collect.public_project(info, None)
        self.assertEqual([w["branch"] for w in shown["worktrees"]], ["main", "feat/x"])
        self.assertEqual([w["dirty"] for w in shown["worktrees"]], [0, 1])
        self.assertEqual([v["ok"] for v in shown["worktrees"][1]["verify"]], [False, True])
        self.assertEqual(shown["worktrees"][1]["verify"][0]["consecutive_fails"], 2)
        self.assertEqual(shown["commits"][0]["subject"], "最初")
        self.assertNotIn(str(self.w), json.dumps(shown))  # 絶対パスを出さない

    def test_missing_repo(self):
        info = asyncio.run(collect.project_info({"name": "x", "path": str(self.w / "none")}))
        self.assertIsNotNone(info["error"])

    def test_not_a_repo(self):
        (self.w / "plain").mkdir()
        info = asyncio.run(collect.project_info({"name": "x", "path": str(self.w / "plain")}))
        self.assertEqual((info["git"], info["error"]), (False, None))

    def test_empty_repo(self):
        r = self.w / "empty"
        r.mkdir()
        self.git(r, "init", "-q", "-b", "main")
        info = asyncio.run(collect.project_info({"name": "x", "path": str(r)}))
        self.assertEqual((info["error"], info["commits"], len(info["worktrees"])), (None, [], 1))


class Agents(Base):
    def session(self, sid, cwd, view="working", **kw):
        return {"session_id": sid, "cwd": str(cwd), "project": "秘密の案件", "branch": "b", "view": view,
                "subagents": [], "at": 1, "tool": "Bash", **kw}

    def collect(self, *sessions):
        self.command("agent-devkit-hud", json.dumps(sessions))
        projects = [{"name": "p", "path": "/r/p", "worktrees": [{"path": "/r/p"}, {"path": "/r/p/.claude/worktrees/x"}]},
                    {"name": "nested", "path": "/r/p/sub", "worktrees": []}]
        return asyncio.run(collect.agents(projects))

    def test_place(self):
        got = self.collect(self.session("1", "/r/p/.claude/worktrees/x/src"), self.session("2", "/r/p/sub"),
                           self.session("3", "/r/p2"))
        self.assertEqual(sorted(a["project"] for a in got), sorted(["p", "nested", "その他"]))
        # リストに無いものは、プロジェクト名もブランチも出さない
        self.assertNotIn("秘密の案件", json.dumps(got, ensure_ascii=False))
        self.assertEqual([a["branch"] for a in got if a["project"] == "その他"], [""])

    def test_order_and_subagents(self):
        got = self.collect(self.session("1", "/r/p", "idle", subagents=["a", "b"]), self.session("2", "/r/p"),
                           self.session("3", "/r/p", "permission"))
        self.assertEqual([a["view"] for a in got], ["permission", "working", "idle"])
        self.assertEqual((got[2]["subagents"], got[2]["tool"]), (2, None))

    def test_failure_is_not_empty(self):
        self.command("agent-devkit-hud", "", 1)
        with self.assertRaises(collect.CollectError):
            asyncio.run(collect.agents([]))


class Usage(Base):
    def test_usage(self):
        self.assertIsNone(collect.usage()["five_hour"])
        collect.usage_file().write_text(json.dumps({
            "five_hour": {"used_percentage": 42.7, "resets_at": 2000}, "seven_day": {"used_percentage": 5, "resets_at": 900}, "at": 800}))
        got = collect.usage(now=1000)
        self.assertEqual(got["five_hour"], {"used": 42, "resets_at": 2000})  # HUD と同じく切り捨て
        self.assertIsNone(got["seven_day"])  # リセットを過ぎたら不明


class GitHub(Base):
    def test_check_state(self):
        done = lambda c: {"status": "COMPLETED", "conclusion": c}  # noqa: E731
        self.assertIsNone(collect.check_state([]))
        self.assertEqual(collect.check_state([done("SUCCESS"), done("SKIPPED")]), "ok")
        self.assertEqual(collect.check_state([done("SUCCESS"), {"status": "IN_PROGRESS", "conclusion": ""}]), "running")
        self.assertEqual(collect.check_state([{"state": "PENDING"}, done("FAILURE")]), "failed")
        self.assertEqual(collect.check_state([{"state": "SUCCESS"}]), "ok")

    def test_no_remote(self):
        self.assertIsNone(asyncio.run(collect.github_info(str(self.repo()))))

    def test_failure_keeps_old_value(self):
        r = self.repo()
        self.git(r, "remote", "add", "origin", "https://github.com/example/x")
        self.command("gh", "", 1)

        async def go():
            hub = server.Hub()
            hub.projects = [{"path": str(r)}]
            hub.github = {str(r): {"issues": [1], "at": 5}, "/gone": None}
            await hub.refresh_github()
            return hub.github

        got = asyncio.run(go())
        self.assertEqual(list(got), [str(r)])
        self.assertEqual((got[str(r)]["issues"], got[str(r)]["at"]), ([1], 5))
        self.assertIn("error", got[str(r)])


class Server(Base):
    def client(self, host="127.0.0.1"):
        return TestClient(server.create_app(), base_url=f"http://{host}")

    def test_pages(self):
        with self.client() as c:
            for path in ("/", "/app.js", "/style.css"):
                r = c.get(path, headers={"Origin": "https://evil.example"})
                self.assertEqual(r.status_code, 200)
                self.assertIn("default-src 'none'", r.headers["content-security-policy"])
                self.assertNotIn("access-control-allow-origin", r.headers)
            self.assertEqual(c.post("/events").status_code, 405)
            self.assertEqual(c.get("/docs").status_code, 404)
            self.assertEqual(c.get("/..%2fcollect.py").status_code, 404)

    def test_host(self):
        with self.client("evil.example") as c:
            self.assertEqual(c.get("/").status_code, 400)
        with self.client("dev.example.ts.net") as c:
            self.assertEqual(c.get("/").status_code, 200)

    def test_stream(self):
        r = self.repo()
        self.projects(f'[[project]]\nname="proj"\npath="{r}"\n')
        self.command("agent-devkit-hud", json.dumps([{"session_id": "s", "cwd": str(r), "branch": "main",
                                                      "view": "permission", "subagents": [], "at": int(time.time())}]))

        async def go():
            hub = server.Hub()
            loop = asyncio.create_task(hub.loop())
            stream = hub.stream()
            first = await asyncio.wait_for(anext(stream), 15)
            self.assertTrue(hub.wake.is_set())
            # 変わらなければ送らない
            version = hub.version
            await hub.refresh()
            self.assertEqual(hub.version, version)
            # 状態が変わったら送る
            self.command("agent-devkit-hud", "[]")
            second = await asyncio.wait_for(anext(stream), 15)
            await stream.aclose()
            self.assertFalse(hub.wake.is_set())  # 見ている人がいなければ集めない
            loop.cancel()
            return first, second

        first, second = (json.loads(x.removeprefix("data: ")) for x in asyncio.run(go()))
        self.assertEqual((first["agents"][0]["project"], first["agents"][0]["view"]), ("proj", "permission"))
        self.assertEqual(first["projects"][0]["worktrees"][0]["branch"], "main")
        self.assertEqual((second["agents"], second["agents_error"]), ([], None))


if __name__ == "__main__":
    unittest.main()
