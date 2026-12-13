"""セッションの時系列の単体テスト (設計書 §6.7 の 4c)。作り物のイベントを使う。"""

import asyncio
import json
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_dashboard import Base, server  # noqa: E402
import ingest  # noqa: E402
import trace  # noqa: E402
import usage_db  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402


def ev(at, event, tool="", use="", agent="", **kw):
    return {"session": "s", "at": at, "event": event, "tool": tool, "tool_use": use, "agent": agent,
            "agent_type": "", "dur": None, "interrupted": 0, "source": "", "repo": "/r", **kw}


def brief(turns):
    return [(t["status"], [(i["name"], i["status"]) for i in t["items"]]) for t in turns]


class Build(unittest.TestCase):
    def test_turns_and_results(self):
        got = trace.build([
            ev(0, "SessionStart"), ev(1, "UserPromptSubmit"),
            ev(2, "PreToolUse", "Bash", "a"), ev(4, "PostToolUse", "Bash", "a", dur=1990),
            ev(5, "PreToolUse", "Bash", "b"), ev(6, "PostToolUseFailure", "Bash", "b", dur=900),
            ev(7, "PreToolUse", "Bash", "c"), ev(8, "PostToolUseFailure", "Bash", "c", interrupted=1),
            ev(9, "Stop"), ev(20, "UserPromptSubmit"), ev(21, "StopFailure")], alive=True)
        self.assertEqual(brief(got), [("ok", [("Bash", "ok"), ("Bash", "failed"), ("Bash", "interrupted")]), ("failed", [])])
        self.assertEqual((got[0]["end"], got[0]["items"][0]["dur"], got[0]["items"][0]["wait"]), (9, 1.99, None))

    def test_permission(self):
        events = [ev(1, "UserPromptSubmit"), ev(2, "PreToolUse", "Bash", "a"), ev(2.1, "PreToolUse", "Edit", "b"),
                  ev(2.2, "PermissionRequest", "Bash")]
        self.assertEqual(brief(trace.build(events, True)), [("running", [("Bash", "permission"), ("Edit", "running")])])
        done = trace.build([*events, ev(32, "PostToolUse", "Bash", "a", dur=5000)], True)[0]["items"][0]
        self.assertEqual((done["status"], done["dur"], done["wait"]), ("ok", 5.0, 25.0))
        # 拒否すると結果が来ないまま次へ進む
        self.assertEqual(brief(trace.build([*events, ev(9, "Stop")], True))[0][1], [("Bash", "none"), ("Edit", "none")])

    def test_subagents(self):
        events = [ev(1, "UserPromptSubmit"), ev(2, "SubagentStart", agent="x", agent_type="Explore"),
                  ev(3, "PreToolUse", "Read", "a", "x"), ev(3.5, "PreToolUse", "Bash", "m"), ev(4, "Stop"),
                  ev(5, "PostToolUse", "Read", "a", "x"), ev(6, "PreToolUse", "Grep", "b", "x"), ev(7, "SubagentStop", agent="x")]
        got = trace.build(events, True)
        # 親の応答が終わっても、サブエージェントのツールは閉じない
        self.assertEqual(brief(got), [("ok", [("Explore", "ok"), ("Read", "ok"), ("Bash", "none"), ("Grep", "none")])])
        shown = trace.public(events, "p", True)["turns"][0]["items"]
        self.assertEqual([(i["name"], i["agent"]) for i in shown], [("Explore", 1), ("Read", 1), ("Grep", 1), ("Bash", 0)])

    def test_out_of_order(self):
        # 結果と許可の確認が、始まりより先に並ぶ
        got = trace.build([ev(1, "UserPromptSubmit"), ev(2, "PostToolUse", "Bash", "a", dur=3), ev(2.01, "PreToolUse", "Bash", "a"),
                           ev(3, "PermissionRequest", "Edit"), ev(3.01, "PreToolUse", "Edit", "b"), ev(9.01, "PostToolUse", "Edit", "b", dur=1000),
                           ev(10, "PreToolUse", "Read", "c"), ev(11, "Stop"), ev(11.01, "PostToolUse", "Read", "c")], True)
        self.assertEqual(brief(got), [("ok", [("Bash", "ok"), ("Edit", "ok"), ("Read", "ok")])])
        bash, edit, _ = got[0]["items"]
        self.assertAlmostEqual(bash["dur"], 0.003)
        self.assertAlmostEqual(edit["wait"], 5.0)
        # 古い許可の確認を、後の無関係なツールに付けない
        late = trace.build([ev(1, "PermissionRequest", "Bash"), ev(5, "PreToolUse", "Bash", "a")], True)
        self.assertEqual(brief(late)[0][1], [("Bash", "running")])

    def test_escape_does_not_count_idle_time(self):
        got = trace.build([ev(1, "UserPromptSubmit"), ev(10, "PreToolUse", "Bash", "a"), ev(7200, "UserPromptSubmit")], True)
        self.assertEqual((got[0]["end"], got[0]["status"], got[0]["items"][0]["end"]), (10, "none", 10))

    def test_escape_then_exit(self):
        got = trace.build([ev(1, "UserPromptSubmit"), ev(10, "PreToolUse", "Bash", "a"), ev(7200, "SessionEnd")], False)
        self.assertEqual((got[0]["end"], got[0]["status"], got[0]["items"][0]["end"]), (10, "none", 10))

    def test_prompt_before_resume(self):
        got = trace.build([ev(1, "UserPromptSubmit"), ev(2, "SubagentStart", agent="x", agent_type="Explore"), ev(3, "PreToolUse", "Read", "a", "x"),
                           ev(900, "UserPromptSubmit"), ev(900.01, "SessionStart", source="resume"), ev(901, "PreToolUse", "Bash", "b")], True)
        self.assertEqual(brief(got), [("none", [("Explore", "none"), ("Read", "none")]), ("running", [("Bash", "running")])])
        self.assertEqual({i["end"] for i in got[0]["items"]}, {3})

    def test_resume_after_kill(self):
        before = [ev(1, "UserPromptSubmit"), ev(2, "SubagentStart", agent="x", agent_type="Explore"), ev(3, "PreToolUse", "Read", "a", "x")]
        got = trace.build([*before, ev(900, "SessionStart", source="resume"), ev(901, "UserPromptSubmit")], True)
        self.assertEqual(brief(got), [("none", [("Explore", "none"), ("Read", "none")]), ("running", [])])
        self.assertEqual({i["end"] for i in [got[0], *got[0]["items"]]}, {3})
        compact = trace.build([*before, ev(900, "SessionStart", source="compact")], True)
        self.assertEqual(brief(compact), [("running", [("Explore", "running"), ("Read", "running")])])
        swapped = trace.build([ev(1, "UserPromptSubmit"), ev(1.01, "SessionStart", source="startup")], True)
        self.assertEqual(brief(swapped), [("running", [])])

    def test_continues_after_stop_hook(self):
        got = trace.build([ev(1, "UserPromptSubmit"), ev(2, "Stop"), ev(5, "PreToolUse", "Edit", "a")], True)
        self.assertEqual(brief(got), [("running", [("Edit", "running")])])

    def test_background_agent_stays_in_its_turn(self):
        got = trace.build([ev(1, "UserPromptSubmit"), ev(2, "SubagentStart", agent="x", agent_type="Explore"), ev(3, "Stop"),
                           ev(4, "UserPromptSubmit"), ev(5, "PreToolUse", "Read", "a", "x")], True)
        self.assertEqual(brief(got), [("ok", [("Explore", "running"), ("Read", "running")]), ("running", [])])

    def test_killed_and_resumed(self):
        events = [ev(1, "UserPromptSubmit"), ev(2, "PreToolUse", "Bash", "a")]
        self.assertEqual(brief(trace.build(events, True)), [("running", [("Bash", "running")])])
        self.assertEqual(brief(trace.build(events, False)), [("none", [("Bash", "none")])])
        ended = trace.build([*events, ev(3, "SessionEnd"), ev(9, "SessionStart"), ev(10, "UserPromptSubmit")], True)
        self.assertEqual([t["status"] for t in ended], ["none", "running"])

    def test_orphans_do_not_fail(self):
        self.assertEqual(trace.build([], False), [])
        trace.build([ev(1, "PostToolUse", "Bash", "a"), ev(2, "SubagentStop", agent="x"), ev(3, "PermissionRequest", "Bash"),
                     ev(4, "SessionEnd")], False)
        self.assertEqual(brief(trace.build([ev(1, "PreToolUse", "Bash", "a")], True)), [("running", [("Bash", "running")])])

    def test_public(self):
        events = [ev(0, "UserPromptSubmit")] + [ev(i, "PreToolUse", f"t{i}", str(i)) for i in range(1, 400)]
        got = trace.public(events, None, True)
        self.assertEqual((got["project"], got["turns"][0]["omitted"], len(got["turns"][0]["items"])), ("その他", 99, trace.ITEMS))
        # 全部省いた指示は、ツールを使わなかったように見えるので送らない
        older = trace.public([ev(-9, "UserPromptSubmit"), ev(-8, "PreToolUse", "x", "x"), *events], "p", True)
        self.assertEqual((len(older["turns"]), older["omitted"]), (1, 1))
        self.assertNotIn("t399", json.dumps(got))
        self.assertIn("t399", json.dumps(trace.public(events, "p", True)))


class Flow(Base):
    def spool(self, *events):
        with (self.w / "run/agent-devkit/events.jsonl").open("a") as f:
            for e in events:
                f.write((e if isinstance(e, str) else json.dumps(e)) + "\n")

    def take(self, times=2):
        async def go():
            i = ingest.Ingest()
            for _ in range(times):
                await i.take_events()
            i.db.close()

        asyncio.run(go())

    def test_ingest_and_serve(self):
        shown, secret = self.repo("shown"), self.repo("secret")
        self.projects(f'[[project]]\nname="shown"\npath="{shown}"\n[[project]]\nname="secret"\npath="{secret}"\ndashboard=false\n')
        self.command("agent-devkit-hud", json.dumps([{"session_id": "live", "cwd": str(shown), "view": "working", "at": 1}]))
        now = time.time()

        def made(session, *cwds):
            for n, cwd in enumerate(cwds):
                for k, (event, kw) in enumerate((("UserPromptSubmit", {}), ("PreToolUse", {"tool": "mcp__client__q", "tool_use": f"u{n}"}))):
                    yield {"session": session, "at": now - 100 + n * 10 + k, "event": event, "cwd": str(cwd), **kw}

        self.spool('{"壊れた', "[]", {"session": "../x", "at": 1, "event": "Stop"}, {"session": "old", "at": now - 20 * 86400, "event": "Stop"},
                   *made("live", shown), *made("hid", secret), *made("moved", secret, shown))
        self.spool(*made("live", shown))  # 同じ行が 2 度来ても増えない
        self.take()
        self.assertEqual([p.name for p in (self.w / "run/agent-devkit").glob("events*")], [])
        with usage_db.open_rw() as db:
            self.assertEqual(db.execute("SELECT session, COUNT(*) FROM events GROUP BY 1").fetchall(), [("hid", 2), ("live", 2), ("moved", 4)])

        app = server.create_app()
        hub = app.state.hub
        with TestClient(app, base_url="http://127.0.0.1") as c:
            live, hid, moved = (trace.public_id(s) for s in ("live", "hid", "moved"))
            self.assertEqual(c.get(f"/trace/{live}").status_code, 503)  # まだ何を見せてよいかわからない

            c.portal.call(hub.refresh)
            got = {s["id"]: (s["project"], s["alive"]) for s in hub.payload["sessions"]}
            self.assertEqual(got, {live: ("shown", True), hid: ("その他", False), moved: ("その他", False)})
            self.assertEqual(c.get(f"/trace/{live}").json()["turns"][0]["items"][0]["name"], "mcp__client__q")
            for sid in (hid, moved):
                body = c.get(f"/trace/{sid}")
                self.assertEqual((body.status_code, body.json()["project"]), (200, "その他"))
                self.assertNotIn("client", body.text)
            for bad in ("0" * 12, "x", "live"):
                self.assertEqual(c.get(f"/trace/{bad}").status_code, 404)

    def test_removed_repository_does_not_take_the_parent_name(self):
        shown = {"/parent": "parent", "/b": "b"}
        self.assertEqual(trace.project_of({"/parent", "/b"}, "/b", shown), "b")
        self.assertIsNone(trace.project_of({"/parent/secret"}, "/parent/secret", shown))
        self.assertIsNone(trace.project_of({"/parent", ""}, "/parent", shown))

    def test_names_of_worktrees(self):
        hub = server.Hub()
        hub.listed = [{"path": "/bare", "hidden": False}, {"path": "/wt2", "hidden": False}, {"path": "/secret", "hidden": True}]
        hub.projects = [{"path": "/bare", "name": "bare", "worktrees": [{"path": "/wt1"}, {"path": "/wt2"}, {"path": "/secret"}]},
                        {"path": "/wt2", "name": "own", "worktrees": []}]
        self.assertEqual(hub.shown(), {"/bare": "bare", "/wt1": "bare", "/wt2": "own"})

    def test_names_do_not_spread_to_unlisted_places(self):
        hub = server.Hub()
        # リポジトリの一部だけを登録した
        hub.listed = [{"path": "/mono/app", "hidden": False}]
        hub.projects = [{"path": "/mono/app", "name": "app", "worktrees": [{"path": "/mono"}, {"path": "/mono-wt"}]}]
        self.assertEqual(hub.shown(), {"/mono/app": "app"})
        # 見せない場所の中の、1 つだけを見せる
        hub.listed = [{"path": "/bare", "hidden": True}, {"path": "/bare/f1", "hidden": False}]
        hub.projects = [{"path": "/bare/f1", "name": "f1", "worktrees": [{"path": "/bare/f1"}, {"path": "/bare/f2"}]}]
        self.assertEqual(hub.shown(), {"/bare/f1": "f1"})
        # リポジトリの中にある worktree だけを登録した
        hub.listed = [{"path": "/r/wt/x", "hidden": False}]
        hub.projects = [{"path": "/r/wt/x", "name": "x", "worktrees": [{"path": "/r"}, {"path": "/r/wt/x"}, {"path": "/other"}]}]
        self.assertEqual(hub.shown(), {"/r/wt/x": "x", "/other": "x"})

    def test_bad_lines_do_not_block(self):
        r, now = self.repo(), time.time()
        good = {"session": "s", "at": now, "event": "Stop", "cwd": str(r)}
        self.spool({**good, "at": now - 1, "cwd": ["x"]}, {**good, "at": now - 2, "cwd": "/a\0b"}, {**good, "at": now - 3, "cwd": "/\ud800"},
                   {**good, "at": now - 4, "tool": "\ud800\0"}, '{"session": "s", "event": "Stop", "at": 1' + "0" * 400 + "}", good)
        self.take()
        with usage_db.open_rw() as db:
            self.assertEqual(db.execute("SELECT COUNT(*), SUM(repo = ?) FROM events", (str(r),)).fetchone(), (5, 2))

    def test_git_failure_is_retried(self):
        r = self.repo()
        wt = self.w / "wt"
        self.git(r, "worktree", "add", "-q", "-b", "x", str(wt))
        self.spool({"session": "s", "at": time.time(), "event": "Stop", "cwd": str(wt)})

        async def go():
            i = ingest.Ingest()
            await i.take_events()
            with mock.patch.object(ingest.collect, "git", side_effect=ingest.collect.CollectError):
                await i.take_events()
            await i.take_events()
            i.db.close()

        asyncio.run(go())
        with usage_db.open_rw() as db:
            self.assertEqual(db.execute("SELECT repo FROM events").fetchall(), [(str(r),)])

    def test_old_events_expire_without_new_ones(self):
        with usage_db.open_rw() as db:
            trace.add(db, [tuple({**ev(time.time() - 20 * 86400, "Stop")}[c] for c in trace.COLUMNS)])
        self.take(1)
        with usage_db.open_rw() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM events").fetchone(), (0,))

    def test_late_writer_is_not_lost(self):
        r = self.repo()
        self.spool({"session": "s", "at": time.time(), "event": "Stop", "cwd": str(r)})
        late = (self.w / "run/agent-devkit/events.jsonl").open("a")
        self.take(1)
        late.write(json.dumps({"session": "s", "at": time.time(), "event": "SessionEnd", "cwd": str(r)}) + "\n")
        late.close()
        self.take(1)
        with usage_db.open_rw() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM events").fetchone(), (2,))


if __name__ == "__main__":
    unittest.main()
