"""dashboard/ の単体テスト (設計書 §6.5)。作り物のデータを使う。

python -m unittest tests/test_dashboard.py   (fastapi、httpx、git が要る)
"""

import asyncio
import hashlib
import json
import os
import shutil
import socket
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


server.GIT_WAIT = 15  # 遅い CI でも、git の収集を待つ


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
        self.assertEqual(collect.load_projects(), [
            {"name": "a", "path": str(self.w / "a"), "hidden": False}, {"name": "b", "path": str(self.w / "b"), "hidden": True}])
        self.projects('[[project]]\npath="~/a"\ndashboard="false"\n')
        self.assertTrue(collect.load_projects()[0]["hidden"])  # 真偽値でなければ、出さないほうに倒す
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

    def test_commit_subjects(self):
        r = self.repo()
        for c in ("\u2028", "\x85", "\x0c", "\x1f"):
            self.git(r, "commit", "-q", "--allow-empty", "-m", f"a{c}b")
        info = asyncio.run(collect.project_info({"name": "x", "path": str(r)}))
        self.assertEqual(len(info["commits"]), 5)

    def test_one_broken_worktree(self):
        r = self.repo()
        wt = self.w / "wt"
        self.git(r, "worktree", "add", "-q", "--lock", "-b", "x", str(wt))
        shutil.rmtree(wt)
        info = asyncio.run(collect.project_info({"name": "x", "path": str(r)}))
        self.assertEqual((info["error"], [w["dirty"] for w in info["worktrees"]]), (None, [0, None]))

    def test_rename_is_one_change(self):
        r = self.repo()
        (r / "a").write_text("x\n")
        self.git(r, "add", "a")
        self.git(r, "commit", "-q", "-m", "a")
        self.git(r, "mv", "a", "b")
        info = asyncio.run(collect.project_info({"name": "x", "path": str(r)}))
        self.assertEqual(info["worktrees"][0]["dirty"], 1)

    def test_timeout_kills_children(self):
        pid = self.w / "pid"
        with self.assertRaises(collect.CollectError):
            asyncio.run(collect.run("sh", "-c", f"sleep 60 & echo $! > '{pid}'; wait", timeout=0.5))
        stat = Path(f"/proc/{pid.read_text().strip()}/stat")
        for _ in range(50):
            if not stat.exists() or stat.read_text().split()[2] == "Z":
                return
            time.sleep(0.1)
        self.fail("孫プロセスが残っている")

    def test_preview(self):
        r = self.repo()
        d = self.w / "state/agent-devkit/preview"
        d.mkdir()
        file = d / f"{hashlib.sha256(str(r).encode()).hexdigest()[:12]}.json"

        def shown():
            info = asyncio.run(collect.project_info({"name": "x", "path": str(r)}))
            return collect.public_project(info, None)["worktrees"][0]["preview"]

        self.assertIsNone(shown())
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            s.listen()
            port = s.getsockname()[1]
            file.write_text(json.dumps({"url": "https://dev.example.ts.net:9101/", "port": port, "app_port": port, "root": "/secret"}))
            self.assertEqual(shown(), {"url": "https://dev.example.ts.net:9101/", "running": True})
        self.assertFalse(shown()["running"])
        file.write_text("{")
        self.assertIsNone(shown())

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

    def test_hidden_and_unlisted_repos_in_a_listed_parent(self):
        src = self.w / "src"
        for name in ("secret", "unlisted", "plain"):
            (src / name).mkdir(parents=True)
        (src / "unlisted/.git").mkdir()
        self.command("agent-devkit-hud", json.dumps(
            [self.session(n, src / n, branch=f"{n}-branch", tool="mcp__client__q") for n in ("secret", "unlisted", "plain")]))
        got = asyncio.run(collect.agents([{"name": "src", "path": str(src)},
                                          {"name": "s", "path": str(src / "secret"), "hidden": True}]))
        self.assertEqual([(a["project"], a["branch"], a["tool"]) for a in got],
                         [("src", "plain-branch", "mcp__client__q"), ("その他", "", None), ("その他", "", None)])

    def test_order_and_subagents(self):
        got = self.collect(self.session("1", "/r/p", "idle", subagents=["a", "b"]), self.session("2", "/r/p"),
                           self.session("3", "/r/p", "permission"))
        self.assertEqual([a["view"] for a in got], ["permission", "working", "idle"])
        self.assertEqual((got[2]["subagents"], got[2]["tool"]), (2, None))
        self.assertEqual((got[2]["model"], got[2]["effort"]), (None, None))

    def test_model(self):
        got = self.collect(self.session("1", "/r/p", model="claude-opus-5-5", effort="high"), self.session("2", "/r/p", model="x", effort=""))
        self.assertEqual({(a["model"], a["effort"]) for a in got}, {("claude-opus-5-5", "high"), ("x", None)})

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

    def test_branch_ci(self):
        def r(sha, name, conclusion, event="push"):
            return {"event": event, "headSha": sha, "workflowName": name, "status": "completed", "conclusion": conclusion, "url": f"{sha}/{name}"}
        self.assertIsNone(collect.branch_ci([], "main"))
        runs = [r("b", "docs", "success"), r("b", "ci", "failure"), r("b", "docs", "failure"), r("a", "old", "failure")]
        self.assertEqual(collect.branch_ci(runs, "main"), {"state": "failed", "url": "b/ci", "branch": "main"})
        self.assertEqual(collect.branch_ci([runs[0], *runs[2:]], "main")["state"], "ok")
        fork = r("f", "ci", "failure", "pull_request")
        self.assertEqual(collect.branch_ci([fork, runs[0]], "main")["state"], "ok")

    def test_success(self):
        r = self.repo()
        self.git(r, "remote", "add", "origin", "https://github.com/example/x")
        prs = [{"number": i, "title": "t", "url": "u", "isDraft": False, "headRefName": "b", "statusCheckRollup": []} for i in range(51)]
        (self.w / "prs").write_text(json.dumps(prs))
        gh = self.bin / "gh"
        gh.write_text(f"""#!/bin/sh
case "$1" in
  repo) echo '{{"defaultBranchRef": {{"name": "trunk"}}, "hasIssuesEnabled": false}}' ;;
  pr) cat '{self.w}/prs' ;;
  run) echo '[]' ;;
  *) exit 1 ;;
esac
""")
        gh.chmod(0o755)
        got = asyncio.run(collect.github_info(str(r)))
        self.assertEqual((got["issues"], len(got["prs"]), got["more_prs"], got["ci"]), (None, 50, True, None))

    def test_no_remote(self):
        self.assertIsNone(asyncio.run(collect.github_info(str(self.repo()))))

    def test_failure_keeps_old_value(self):
        r = self.repo()
        self.git(r, "remote", "add", "origin", "https://github.com/example/x")
        self.command("gh", "", 1)

        async def go():
            hub = server.Hub()
            hub.projects = [{"path": str(r), "git": True}]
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
            # GitHub の「取得中」が終わった後は、変わらなければ送らない
            await hub.github_task
            await hub.refresh()
            version = hub.version
            await hub.refresh()
            self.assertEqual(hub.version, version)
            # 状態が変わったら送る
            self.command("agent-devkit-hud", "[]")
            async with asyncio.timeout(15):
                async for second in stream:  # 途中の値 (GitHub の取得の終わりなど) が先に来ることがある
                    if not json.loads(second.removeprefix("data: "))["agents"]:
                        break
            await stream.aclose()
            self.assertFalse(hub.wake.is_set())  # 見ている人がいなければ集めない
            self.assertIsNone(hub.data)  # 次に開いた人に、古い値を出さない
            loop.cancel()
            return first, second

        first, second = (json.loads(x.removeprefix("data: ")) for x in asyncio.run(go()))
        self.assertEqual((first["agents"][0]["project"], first["agents"][0]["view"]), ("proj", "permission"))
        self.assertEqual(first["projects"][0]["worktrees"][0]["branch"], "main")
        self.assertEqual((second["agents"], second["agents_error"]), ([], None))

    def test_reopen_and_git_failure(self):
        self.projects(f'[[project]]\nname="proj"\npath="{self.repo()}"\n')
        self.command("agent-devkit-hud", "[]")

        async def go():
            hub = server.Hub()
            await hub.refresh()
            self.assertEqual(len(hub.payload["projects"]), 1)
            hub.forget()
            with mock.patch.object(collect, "load_projects", side_effect=ValueError), self.assertLogs("uvicorn.error"):
                await hub.refresh()
                await hub.refresh()  # 次に git を集めるまでの間も、失敗の印を残す
            self.assertTrue(hub.payload["failed"])
            # 前に開いたときの古い値は出さない
            self.assertEqual((hub.payload["projects"], hub.payload["projects_loading"]), ([], True))
            hub.next_git = 0
            await hub.refresh()
            self.assertEqual((hub.payload["failed"], len(hub.payload["projects"])), (False, 1))

        asyncio.run(go())

    def test_failures_are_shown(self):
        self.projects(f'[[project]]\nname="proj"\npath="{self.repo()}"\n')
        self.command("agent-devkit-hud", "[]")

        async def go():
            hub = server.Hub()
            # 1 つのプロジェクトの想定外の失敗は、そのプロジェクトだけに出る
            with mock.patch.object(collect, "project_info", side_effect=ValueError):
                await hub.refresh()
            self.assertFalse(hub.payload["failed"])
            self.assertIsNotNone(hub.payload["projects"][0]["error"])
            # 全体の失敗は、前の値に印を付けて送る
            with mock.patch.object(collect, "usage", side_effect=ValueError), self.assertLogs("uvicorn.error"):
                hub.wake.set()
                loop = asyncio.create_task(hub.loop())
                async with asyncio.timeout(15), hub.changed:
                    await hub.changed.wait_for(lambda: hub.payload["failed"])
                loop.cancel()
            self.assertEqual(len(json.loads(hub.data)["projects"]), 1)

        asyncio.run(go())


if __name__ == "__main__":
    unittest.main()
