"""agent-devkit-preview の単体テスト。docker、tailscale、systemd は作り物に置き換える。"""

import http.server
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "preview"))
import preview  # noqa: E402

MODEL = {
    "name": "x",
    "services": {
        "db": {"container_name": "fixed_db", "image": "mysql", "ports": [{"target": 3306, "published": "4306", "protocol": "tcp"}]},
        "web": {"container_name": "fixed_web", "image": "app:latest", "build": {"context": "/r"}, "restart": "always",
                "ports": [{"target": 8000, "published": "8000", "protocol": "tcp"}], "networks": {"link": None}},
    },
    "networks": {"link": {"name": "fixed-net"}},
    "volumes": {"data": {"name": "x_data"}, "none": None},
}


class Compose(unittest.TestCase):
    def test_choose(self):
        self.assertEqual(preview.choose_service(MODEL, None), ("web", 8000))  # DB は候補にしない
        self.assertEqual(preview.choose_service(MODEL, "web"), ("web", 8000))
        self.assertEqual(preview.choose_service(MODEL, "web:5173"), ("web", 5173))
        two = {"services": {**MODEL["services"], "api": {"ports": [{"target": 9000}]}}}
        for model, wanted in ((two, None), (MODEL, "nope"), (MODEL, "web:x"), ({"services": {"a": {}}}, None)):
            with self.assertRaises(preview.PreviewError):
                preview.choose_service(model, wanted)

    def test_transform(self):
        got = preview.transform(MODEL, "p1", "web", 8000, 40000, [])
        self.assertNotIn("ports", got["services"]["db"])
        self.assertEqual([(p["host_ip"], p["published"], p["target"]) for p in got["services"]["web"]["ports"]], [("127.0.0.1", "40000", 8000)])
        for s in got["services"].values():
            self.assertFalse({"container_name", "restart"} & set(s))
        self.assertNotIn("image", got["services"]["web"])
        self.assertEqual(got["services"]["db"]["image"], "mysql")
        self.assertEqual((got["name"], got["networks"]["link"]["name"], got["volumes"]["data"]["name"], got["volumes"]["none"]["name"]),
                         ("p1", "p1_link", "p1_data", "p1_none"))
        self.assertIn("ports", MODEL["services"]["db"])  # 元は変えない

    def test_images(self):
        web = {"build": {"context": "/r", "tags": ["app:dev"]}, "image": "app"}
        got = preview.transform({"services": {"web": web, "worker": {"image": "app"}, "db": {"image": "mysql"}}}, "p", "web", 1, 2, [])["services"]
        self.assertEqual(got["web"]["build"], {"context": "/r"})
        self.assertNotIn("image", got["web"])
        self.assertEqual((got["worker"]["image"], got["worker"]["pull_policy"]), ("p-web", "never"))  # web が作るもの
        self.assertEqual(got["db"], {"image": "mysql"})
        for a, b in (("app:latest", "app"), ("app", "app:latest"), ("h:5000/app", "h:5000/app:latest")):
            got = preview.transform({"services": {"web": {**web, "image": a}, "worker": {"image": b}}}, "p", "web", 1, 2, [])
            self.assertEqual(got["services"]["worker"]["image"], "p-web")
        got = preview.transform({"services": {"web": web, "worker": {"image": "app:old"}}}, "p", "web", 1, 2, [])
        self.assertEqual(got["services"]["worker"], {"image": "app:old"})

    def test_restart_profiles_and_replicas(self):
        got = preview.transform({"services": {"web": {"profiles": ["x"], "scale": 2, "deploy": {"replicas": 2, "restart_policy": {"condition": "any"}}}}}, "p", "web", 1, 2, [])
        self.assertEqual({k: v for k, v in got["services"]["web"].items() if k != "ports"}, {"deploy": {}})

    def test_database_files_are_separate(self):
        def bind(target, **kw):
            return {"type": "bind", "source": "/r/x", "target": target, **kw}
        s = {"web": {"build": {}, "image": "app", "volumes": [bind("/data")]}, "worker": {"image": "app", "volumes": [bind("/data")]},
             "db": {"volumes": [bind("/var/lib/mysql/"), bind("/src"), bind("/data/db", read_only=True), bind("/data")]}}
        notes = []
        got = preview.transform({"services": s}, "p", "web", 1, 2, notes)
        self.assertEqual([v["type"] for v in got["services"]["db"]["volumes"]], ["volume", "bind", "bind", "volume"])
        for name in ("web", "worker"):
            self.assertEqual(got["services"][name]["volumes"][0]["type"], "bind")  # アプリの素材かもしれない
        self.assertEqual((got["volumes"][got["services"]["db"]["volumes"][0]["source"]], len(notes)), ({"name": "p_preview-data-db-0"}, 2))

    def test_refuses(self):
        for change in ({"volumes": {"d": {"external": True, "name": "shared"}}}, {"networks": {"n": {"external": True}}},
                       {"services": {"web": {"network_mode": "host"}}}, {"services": {"web": {"network_mode": "container:x"}}},
                       {"services": {"web": {"volumes_from": ["container:x"]}}}, {"services": {"web": {"external_links": ["x"]}}},
                       {"volumes": {"d": {"driver_opts": {"type": "none", "device": "/data"}}}}, {"networks": {"n": {"driver": "macvlan"}}}):
            with self.assertRaises(preview.PreviewError):
                preview.transform({**MODEL, **change}, "p", "web", 1, 2, [])


class Ports(unittest.TestCase):
    def test_pick(self):
        free = next(p for p in preview.PORTS if preview.can_bind(p) and preview.can_bind(p + preview.APP_OFFSET))
        self.assertEqual(preview.pick_port(None, set()), free)
        self.assertEqual(preview.pick_port(9150, set()), 9150)
        self.assertNotEqual(preview.pick_port(9150, {9150}), 9150)
        self.assertIn(preview.pick_port(80, set()), preview.PORTS)
        with self.assertRaises(preview.PreviewError):
            preview.pick_port(None, set(preview.PORTS))

    def test_open_to_others(self):
        for addr, expected in (("127.0.0.1", False), ("0.0.0.0", True)):
            with socket.socket() as s:
                s.bind((addr, 0))
                s.listen()
                self.assertEqual(preview.open_to_others(s.getsockname()[1]), expected)


class App(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(302 if self.path == "/go" else 200)
        self.send_header("Location", f"http://localhost:{self.server.server_port}/next")
        self.end_headers()
        self.wfile.write(json.dumps({k.lower(): v for k, v in self.headers.items()}).encode())

    def log_message(self, *_):
        pass


class Proxy(unittest.TestCase):
    def test_looks_like_localhost(self):
        app = http.server.ThreadingHTTPServer(("127.0.0.1", 0), App)
        threading.Thread(target=app.serve_forever, daemon=True).start()
        self.addCleanup(app.server_close)
        self.addCleanup(app.shutdown)
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port, host = s.getsockname()[1], "dev.example.ts.net"
        with tempfile.TemporaryDirectory() as d:
            conf = Path(d) / "c"
            conf.write_text(preview.caddyfile(host, port, app.server_port))
            caddy = subprocess.Popen(["caddy", "run", "--adapter", "caddyfile", "--config", str(conf)], env={**os.environ, "HOME": d},
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.addCleanup(caddy.wait)
            self.addCleanup(caddy.terminate)
            for _ in range(100):
                if not preview.can_bind(port):
                    break
                time.sleep(0.1)

            class Stay(urllib.request.HTTPRedirectHandler):
                def redirect_request(self, *_):
                    return None

            def get(path="/", **headers):
                r = urllib.request.Request(f"http://127.0.0.1:{port}{path}", headers={"Host": f"{host}:{port}", **headers})
                try:
                    return urllib.request.build_opener(Stay).open(r, timeout=5)
                except urllib.error.HTTPError as e:
                    return e

            outside, inside = f"https://{host}:{port}", f"localhost:{app.server_port}"
            seen = json.load(get(Origin=outside, Referer=f"{outside}/a"))
            self.assertEqual((seen["host"], seen["x-forwarded-host"], seen["origin"], seen["referer"]),
                             (inside, inside, f"http://{inside}", f"http://{inside}/a"))
            for other in ("https://evil.example", f"{outside}0", f"https://{host}"):
                self.assertEqual(json.load(get(Origin=other))["origin"], other)  # よそからの要求は、そのまま見せる
            self.assertEqual(get("/go").headers["Location"], f"{outside}/next")
            self.assertEqual(get(Host="evil.example").read(), b"")  # 違う Host ではアプリに届かない


class Flow(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.w = Path(os.path.realpath(tmp.name))
        self.repo = self.w / "Proj"
        self.repo.mkdir()
        env = {"HOME": str(self.w), "XDG_STATE_HOME": str(self.w / "state"), "XDG_CONFIG_HOME": str(self.w / "config"),
               **{f"GIT_{r}_{k}": "t@example.invalid" for r in ("AUTHOR", "COMMITTER") for k in ("NAME", "EMAIL")}}
        for p in (mock.patch.dict(os.environ, env), mock.patch.object(preview, "run", self.fake_run),
                  mock.patch.object(preview, "show", self.fake_show), mock.patch.object(preview, "WAIT", 0), mock.patch.object(preview, "answers", lambda _: self.healthy),
                  mock.patch.object(preview, "can_bind", lambda port: port not in self.bound), mock.patch.object(preview.shutil, "which", lambda n: f"/bin/{n}")):
            p.start()
            self.addCleanup(p.stop)
        self.real_run("git", "init", "-q", "-b", "main")
        self.real_run("git", "commit", "-q", "--allow-empty", "-m", "x")
        (self.repo / "compose.yaml").touch()
        self.calls, self.units, self.bound, self.healthy, self.up_code = [], set(), set(), True, 0
        self.app, self.tailscale, self.docker_down = True, True, False
        for s in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
            self.addCleanup(signal.signal, s, signal.getsignal(s))
        self.serve = {"9100": "http://127.0.0.1:1234"}  # ほかの用途

    def real_run(self, *cmd):
        return subprocess.run(cmd, cwd=self.repo, check=True, capture_output=True, text=True).stdout

    def fake_show(self, *cmd, cwd=None, held=None):
        self.calls.append(cmd)
        if callable(self.up_code):
            return self.up_code()
        return self.up_code

    def fake_run(self, *cmd, cwd=None, check=True, timeout=0):
        self.calls.append(cmd)
        if cmd[0] == "git":
            try:
                return self.real_run(*cmd)
            except subprocess.CalledProcessError as e:
                raise preview.PreviewError("git") from e
        if cmd[:2] == ("tailscale", "status"):
            return json.dumps({"Self": {"DNSName": "dev.example.ts.net."}})
        if cmd[0] == "tailscale" and not self.tailscale:
            raise preview.PreviewError("tailscaled")
        if cmd[:3] == ("tailscale", "serve", "status"):
            return json.dumps({"TCP": {p: {"HTTPS": True} for p in self.serve},
                               "Web": {f"dev.example.ts.net:{p}": {"Handlers": {"/": {"Proxy": t}}} for p, t in self.serve.items()}})
        if cmd[:2] == ("tailscale", "serve"):
            port = next(c for c in cmd if c.startswith("--https=")).removeprefix("--https=")
            if cmd[-1] == "off":
                del self.serve[port]
            else:
                self.serve[port] = cmd[-1]
        if "config" in cmd:
            return json.dumps(MODEL)
        if "ps" in cmd:
            if self.docker_down:
                raise preview.PreviewError("docker")
            return "id\n" if self.app else ""
        if cmd[0] == "systemd-run":
            name = next(c for c in cmd if c.startswith("--unit=")).removeprefix("--unit=")
            self.units.add(name)
            if name.endswith("-proxy.service"):
                self.bound.add(preview.load_all()[-1]["port"])
        if cmd[:3] == ("systemctl", "--user", "stop"):
            self.units.discard(cmd[3])
            self.bound.clear()
        if cmd[:3] == ("systemctl", "--user", "is-active"):
            return "active" if cmd[3] in self.units else "inactive"
        return ""

    def cli(self, *args):
        with mock.patch("builtins.print") as out:
            code = preview.main([*args, str(self.repo)] if args[0] in ("up", "down") else list(args))
        return code, "\n".join(str(c.args[0]) for c in out.call_args_list)

    def files(self):
        return sorted(p.name for p in (self.w / "state/agent-devkit/preview").iterdir() if p.suffix != ".lock")

    def test_up_and_down(self):
        self.assertEqual(self.cli("up"), (0, "https://dev.example.ts.net:9101/"))  # ほかが使う 9100 は避ける
        self.assertEqual(self.serve["9101"], "http://127.0.0.1:9101")
        p = preview.load_all()[0]
        self.assertEqual((p["branch"], p["service"], p["project"]), ("main", "web", f"preview-proj-{p['id']}"))
        for f in self.files():
            self.assertEqual((self.w / "state/agent-devkit/preview" / f).stat().st_mode & 0o777, 0o600, f)
        self.assertEqual(self.cli("up")[1], "https://dev.example.ts.net:9101/")  # 作り直しても URL は同じ
        self.assertEqual(self.cli("down")[0], 0)
        self.assertEqual((self.serve, self.units), ({"9100": "http://127.0.0.1:1234"}, set()))
        self.assertFalse(any("--volumes" in c for c in self.calls))  # 頼まれなければデータは消さない
        self.cli("down", "--volumes")
        self.assertEqual(self.files(), [])
        self.assertTrue(any("--volumes" in c for c in self.calls))

    def test_failure_leaves_nothing_open(self):
        self.up_code = 1
        self.assertEqual(self.cli("up")[0], 1)
        self.up_code, self.healthy = 0, False
        self.assertEqual(self.cli("up", "--timeout", "0")[0], 1)
        self.assertEqual((list(self.serve), self.units), (["9100"], set()))
        self.assertTrue(any("down" in c for c in self.calls))

    def test_command(self):
        (self.w / "config/agent-devkit").mkdir(parents=True)
        (self.w / "config/agent-devkit/projects.toml").write_text(f'[[project]]\npath="{self.repo}"\npreview_command="npx vite --port $PORT"\n')
        self.assertEqual(self.cli("up")[0], 0)
        unit = next(c for c in self.calls if c[0] == "systemd-run" and c[-1] == "npx vite --port $$PORT")
        self.assertIn(f"--setenv=PORT={preview.load_all()[0]['app_port']}", unit)
        self.assertFalse(any(c[0] == "docker" for c in self.calls))

    def downs(self, volumes):
        return [c for c in self.calls if "down" in c and ("--volumes" in c) == volumes]

    def test_gc_closes_dead_apps(self):
        self.cli("up")
        self.cli("gc")
        self.assertIn("9101", self.serve)
        self.app = False
        self.calls.clear()
        self.cli("gc")
        self.assertEqual((list(self.serve), self.units, len(preview.load_all())), (["9100"], set(), 1))
        self.assertFalse(self.downs(False) + self.downs(True))  # ログを見られるよう、コンテナは残す

    def test_gc_when_docker_does_not_answer(self):
        self.cli("up")
        self.docker_down = True
        self.bound.add(19101)  # 動いている
        self.cli("gc")
        self.assertIn("9101", self.serve)
        self.bound.discard(19101)
        self.cli("gc")
        self.assertNotIn("9101", self.serve)

    def test_gc_continues_after_a_broken_record(self):
        self.cli("up")
        preview.write_private(preview.state_dir() / f"{'0' * 12}.json", json.dumps({"id": "0" * 12, "root": str(self.repo)}))
        self.app = False
        self.assertEqual(self.cli("gc")[0], 0)
        self.assertNotIn("9101", self.serve)

    def test_lock_is_released_even_if_a_child_keeps_it(self):
        with preview.own("x") as held:
            child = subprocess.Popen(["sleep", "30"], pass_fds=(held,))
            self.addCleanup(child.wait)
            self.addCleanup(child.kill)
        with preview.own("x"):
            pass

    def test_removed(self):
        sub = self.repo / "real"
        sub.mkdir()
        link = self.w / "link"
        link.symlink_to(sub)
        self.real_run("git", "worktree", "add", "-q", "-b", "x", str(link / "wt"))
        p = {"root": str(sub / "wt"), "main": str(self.repo)}
        self.assertFalse(preview.removed(p))  # 一覧のパスにシンボリックリンクが入っている
        self.assertFalse(preview.removed({**p, "main": str(sub)}))  # 元の場所がマウントされていない
        self.assertFalse(preview.removed({**p, "root": str(link / "wt")}))  # 記録の側に入っている
        self.real_run("git", "worktree", "remove", "--force", str(link / "wt"))
        self.assertTrue(preview.removed(p))

    def test_switching_to_command_keeps_track_of_data(self):
        self.cli("up")
        (self.w / "config/agent-devkit").mkdir(parents=True)
        (self.w / "config/agent-devkit/projects.toml").write_text(f'[[project]]\npath="{self.repo}"\npreview_command="x"\n')
        self.cli("up")
        self.cli("down")
        self.assertEqual(len(preview.load_all()), 1)
        self.cli("down", "--volumes")
        self.assertEqual((len(self.downs(True)), self.files()), (1, []))

    def test_gc_after_killed_up(self):
        self.cli("up")
        preview.save({**preview.load_all()[0], "state": "starting"})
        self.cli("gc")
        self.assertEqual((list(self.serve), preview.load_all()[0]["state"]), (["9100"], "stopped"))

    def test_gc_keeps_data_until_really_removed(self):
        wt = self.w / "wt"
        self.real_run("git", "worktree", "add", "-q", "-b", "x", str(wt))
        (wt / "compose.yaml").touch()
        with mock.patch("builtins.print"):
            preview.main(["up", str(wt)])
        wt.rename(self.w / "moved")  # 見えないだけ
        self.cli("gc")
        self.cli("gc")
        self.assertEqual((list(self.serve), len(self.downs(True)), len(preview.load_all())), (["9100"], 0, 1))
        (self.w / "moved").rename(wt)
        self.cli("gc")
        self.assertNotIn("missing", preview.load_all()[0])
        self.real_run("git", "worktree", "remove", "--force", str(wt))
        self.cli("gc")
        self.assertEqual((len(self.downs(True)), self.files()), (1, []))

    def test_gc_gives_up_after_days(self):
        self.cli("up")
        p = preview.load_all()[0]
        preview.save({**p, "root": str(self.w / "gone"), "main": str(self.w / "gone")})  # リポジトリごと見えない
        self.cli("gc")
        self.assertEqual(len(preview.load_all()), 1)
        preview.save({**preview.load_all()[0], "missing": 1})
        self.cli("gc")
        self.assertEqual(self.files(), [])

    def test_keeps_record_when_still_open(self):
        self.cli("up")
        self.tailscale = False
        self.assertEqual(self.cli("down", "--volumes")[0], 1)
        self.assertEqual(len(preview.load_all()), 1)
        self.tailscale = True
        self.assertEqual(self.cli("down", "--volumes")[0], 0)
        self.assertEqual((list(self.serve), self.files()), (["9100"], []))

    def test_one_operation_at_a_time(self):
        codes = []

        def meanwhile():
            codes.extend([self.cli("down", "--volumes")[0], self.cli("up")[0], self.cli("gc")[0]])
            return 0

        self.up_code = meanwhile
        self.assertEqual(self.cli("up")[0], 0)
        self.assertEqual((codes, self.downs(True), self.downs(False)), ([1, 1, 0], [], []))

    def test_terminated_up_is_cleaned(self):
        self.up_code = lambda: os.kill(os.getpid(), signal.SIGTERM) or time.sleep(1)
        with self.assertRaises(SystemExit):
            self.cli("up")
        self.assertEqual((list(self.serve), preview.load_all()[0]["state"], len(self.downs(False))), (["9100"], "stopped", 1))

    def test_does_not_close_others(self):
        self.cli("up")
        self.serve["9101"] = "http://127.0.0.1:5555"  # 手で別のものに使い直した
        self.cli("down")
        self.assertIn("9101", self.serve)


if __name__ == "__main__":
    unittest.main()
