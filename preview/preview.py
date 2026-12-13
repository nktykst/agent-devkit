"""開発中の Web アプリを起動し、tailnet の中のブラウザ (PC、スマホ) で開けるようにする (設計書 §3.2 の 5)。

ブラウザ → tailscale serve (HTTPS) → Caddy (127.0.0.1) → アプリ (127.0.0.1)

Caddy は、アプリから見て localhost で開いているように Host などを書き換える。開発サーバーの多くは
localhost 以外の Host を断るので、アプリの設定を変えずに済むようにするため。
"""

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import tomllib
import urllib.error
import urllib.request
from pathlib import Path

PORTS = range(9100, 9200)  # 外に見せるポート。tailscale serve と Caddy が同じ番号を使う
# 画面ではないことが明らかなポート (データベースなど)
NOT_WEB = {1433, 1521, 3306, 5432, 5672, 6379, 9042, 9200, 9300, 11211, 27017}
COMPOSE_FILES = ("compose.yaml", "compose.yml", "docker-compose.yaml", "docker-compose.yml")


class PreviewError(Exception):
    """使う人に伝えて終わる失敗。"""


# ---- 状態 ----


def state_dir() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state"
    d = Path(base) / "agent-devkit" / "preview"
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    d.chmod(0o700)
    return d


def write_private(path: Path, text: str) -> None:
    tmp = path.with_suffix(f".tmp{os.getpid()}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    tmp.rename(path)


def load_all() -> list[dict]:
    found = []
    for f in sorted(state_dir().glob("*.json")):
        if re.fullmatch(r"[0-9a-f]{12}", f.stem):
            with contextlib.suppress(OSError, ValueError):
                found.append(json.loads(f.read_text()))
    return found


def save(p: dict) -> None:
    write_private(state_dir() / f"{p['id']}.json", json.dumps(p, ensure_ascii=False))


@contextlib.contextmanager
def lock():
    with (state_dir() / "lock").open("w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


# ---- 外のコマンド ----


def run(*cmd: str, cwd: str | Path | None = None, check: bool = True, stdin: str | None = None) -> str:
    try:
        r = subprocess.run(cmd, cwd=cwd, input=stdin, capture_output=True, text=True)
    except FileNotFoundError as e:
        raise PreviewError(f"{cmd[0]} がありません") from e
    if check and r.returncode != 0:
        raise PreviewError(f"{' '.join(cmd[:4])} が失敗しました:\n{(r.stderr or r.stdout).strip()[-2000:]}")
    return r.stdout


def show(*cmd: str, cwd: str | Path | None = None) -> int:
    """出力をそのまま見せる。"""
    return subprocess.run(cmd, cwd=cwd, stdout=sys.stderr).returncode


def git_root(path: str) -> str:
    return os.path.realpath(run("git", "-C", path, "rev-parse", "--show-toplevel").strip())


def main_root(root: str) -> str:
    common = run("git", "-C", root, "rev-parse", "--path-format=absolute", "--git-common-dir").strip()
    return os.path.realpath(os.path.dirname(common)) if os.path.basename(common) == ".git" else root


def tailnet_host() -> str:
    name = (json.loads(run("tailscale", "status", "--json")).get("Self") or {}).get("DNSName", "").rstrip(".")
    if not name:
        raise PreviewError("Tailscale につながっていません")
    return name


def serve_ports() -> dict[int, str]:
    """tailscale serve が使っているポートと、その送り先 (HTTPS でなければ空)。"""
    conf = json.loads(run("tailscale", "serve", "status", "--json") or "{}") or {}
    found = {int(p): "" for p in conf.get("TCP") or {}}
    for name, web in (conf.get("Web") or {}).items():
        handlers = web.get("Handlers") or {}
        found[int(name.rsplit(":", 1)[1])] = (handlers.get("/") or {}).get("Proxy", "") if len(handlers) == 1 else ""
    return found


def serve_off(port: int) -> None:
    # 同じポートを別のものに使い直していたら、触らない
    if serve_ports().get(port) == f"http://127.0.0.1:{port}":
        run("tailscale", "serve", f"--https={port}", "off")


def unit(p: dict, part: str) -> str:
    return f"agent-devkit-preview-{p['id']}-{part}.service"


def start_unit(p: dict, part: str, cwd: str, env: dict[str, str], *cmd: str) -> None:
    run("systemctl", "--user", "stop", unit(p, part), check=False)
    run("systemctl", "--user", "reset-failed", unit(p, part), check=False)
    run("systemd-run", "--user", "--collect", f"--unit={unit(p, part)}", f"--working-directory={cwd}",
        *(f"--setenv={k}={v}" for k, v in env.items()), "--", *cmd)


def active(p: dict, part: str) -> bool:
    return run("systemctl", "--user", "is-active", unit(p, part), check=False).strip() == "active"


# ---- ポート ----


def can_bind(port: int) -> bool:
    with socket.socket() as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def pick_port(previous: int | None, others: set[int]) -> int:
    """前に使ったポートが空いていれば同じにする (URL が変わらないように)。"""
    for port in [*([previous] if previous in PORTS else []), *PORTS]:
        if port not in others and can_bind(port):
            return port
    raise PreviewError("空いているポートがありません。agent-devkit-preview list で、使っていないものを止めてください")


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def open_to_others(port: int, tables=("/proc/net/tcp", "/proc/net/tcp6")) -> bool:
    """port を、localhost 以外のアドレスで待ち受けているものがあるか。"""
    local = {"0100007F", "00000000000000000000000001000000", "0000000000000000FFFF00000100007F"}
    for table in tables:
        with contextlib.suppress(OSError):
            for line in Path(table).read_text().splitlines()[1:]:
                f = line.split()
                addr, _, hexport = f[1].partition(":")
                if f[3] == "0A" and int(hexport, 16) == port and addr not in local:
                    return True
    return False


# ---- 設定 ----


def settings(root: str, main: str) -> dict:
    """projects.toml の、この worktree か元のリポジトリの設定。"""
    base = os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"
    try:
        entries = tomllib.loads((Path(base) / "agent-devkit" / "projects.toml").read_text()).get("project", [])
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        raise PreviewError("projects.toml を読めません") from e
    by_path = {os.path.realpath(os.path.expanduser(e["path"])): e for e in entries if isinstance(e.get("path"), str)}
    return by_path.get(root) or by_path.get(main) or {}


def choose_service(model: dict, wanted: str | None) -> tuple[str, int]:
    """見せるサービスとポート。wanted は「サービス」か「サービス:ポート」。"""
    services = model.get("services") or {}
    if wanted:
        name, _, port = wanted.partition(":")
        if name not in services:
            raise PreviewError(f"サービス {name} がありません (あるもの: {', '.join(services)})")
        if port:
            if not port.isdecimal():
                raise PreviewError(f"ポートの書き方が違います: {wanted}")
            return name, int(port)
        services = {name: services[name]}
    found = [(name, int(p["target"])) for name, s in services.items() for p in s.get("ports") or []
             if p.get("protocol", "tcp") == "tcp" and int(p["target"]) not in NOT_WEB]
    found = list(dict.fromkeys(found))
    if len(found) == 1:
        return found[0]
    shown = "、".join(f"{n}:{p}" for n, p in found) or "なし"
    raise PreviewError(f"見せるポートを決められません (候補: {shown})。--service サービス:ポート で指定してください")


def transform(model: dict, project: str, service: str, target: int, app_port: int) -> dict:
    """docker compose config の結果を、ほかの worktree や普段の起動とぶつからない形にする。"""
    model = json.loads(json.dumps(model))
    model["name"] = project
    for name, s in (model.get("services") or {}).items():
        if s.get("network_mode") == "host":
            raise PreviewError(f"{name} は network_mode: host なので、ポートを閉じられません")
        s.pop("container_name", None)
        s.pop("ports", None)  # 見せるもの以外は、ホストに出さない
        s.pop("restart", None)  # 再起動の後に、勝手に動き出さない
        if "build" in s:
            s.pop("image", None)  # 別の worktree のイメージを上書きしない
    model["services"][service]["ports"] = [
        {"mode": "ingress", "host_ip": "127.0.0.1", "target": target, "published": str(app_port), "protocol": "tcp"}]
    for key, kind in (("networks", "ネットワーク"), ("volumes", "ボリューム")):
        for name, v in (model.get(key) or {}).items():
            if v and v.get("external"):
                raise PreviewError(f"{kind} {name} は external (この Compose の外のもの) なので、起動しません。ほかの環境のデータに触るおそれがあります")
            model[key][name] = {**(v or {}), "name": f"{project}_{name}"}
    return model


def caddyfile(host: str, port: int, app_port: int) -> str:
    outside, inside = f"https://{host}:{port}", f"localhost:{app_port}"
    pattern = re.escape(outside)
    return f"""{{
	admin off
	auto_https off
	persist_config off
}}
http://{host}:{port} {{
	bind 127.0.0.1
	reverse_proxy 127.0.0.1:{app_port} {{
		header_up Host {inside}
		header_up X-Forwarded-Host {inside}
		header_up Origin `^{pattern}$` `http://{inside}`
		header_up Referer `^{pattern}/` `http://{inside}/`
		header_down Location `^https?://(localhost|127\\.0\\.0\\.1)(:{app_port})?/` `{outside}/`
	}}
}}
"""


# ---- 操作 ----


def compose(p: dict) -> list[str]:
    return ["docker", "compose", "-p", p["project"], "-f", str(state_dir() / f"{p['id']}.compose")]


def stop(p: dict, volumes: bool) -> None:
    """動いているものを止める。記録は残す。"""
    with contextlib.suppress(PreviewError):
        serve_off(p["port"])
    for part in ("proxy", "app"):
        run("systemctl", "--user", "stop", unit(p, part), check=False)
    if p["kind"] == "compose" and (state_dir() / f"{p['id']}.compose").exists():
        run(*compose(p), "down", "--remove-orphans", *(["--volumes", "--rmi", "local"] if volumes else []), cwd=state_dir())


def forget(p: dict) -> None:
    for suffix in (".json", ".compose", ".caddy"):
        (state_dir() / f"{p['id']}{suffix}").unlink(missing_ok=True)


def answers(port: int) -> bool:
    """HTTP で何か返すか。エラーの応答でも、動いてはいる。"""
    req = urllib.request.Request(f"http://127.0.0.1:{port}/", headers={"Host": f"localhost:{port}"})

    class Stay(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *_):
            return None

    try:
        urllib.request.build_opener(urllib.request.ProxyHandler({}), Stay).open(req, timeout=5).close()
    except urllib.error.HTTPError:
        return True
    except (OSError, ValueError, urllib.error.URLError):
        return False
    return True


def dead(p: dict) -> bool:
    if p["kind"] == "command":
        return not active(p, "app")
    return not run(*compose(p), "ps", "-q", "--status", "running", p["service"], cwd=state_dir(), check=False).strip()


def logs(p: dict, lines: int = 60) -> str:
    if p["kind"] == "compose":
        return run(*compose(p), "logs", "--no-color", "--tail", str(lines), cwd=state_dir(), check=False)
    return run("journalctl", "--user", "-u", unit(p, "app"), "-n", str(lines), "-o", "cat", "--no-pager", check=False)


def up(root: str, service: str | None, timeout: int) -> dict:
    main = main_root(root)
    conf = settings(root, main)
    ident = hashlib.sha256(root.encode()).hexdigest()[:12]
    old = next((p for p in load_all() if p["id"] == ident), None)
    name = re.sub(r"[^a-z0-9]+", "-", os.path.basename(main).lower()).strip("-") or "app"
    p = {"id": ident, "root": root, "branch": run("git", "-C", root, "branch", "--show-current").strip(),
         "project": f"preview-{name}-{ident}", "app_port": free_port(), "at": int(time.time())}
    command = conf.get("preview_command")
    model = None
    if command and not service:
        p |= {"kind": "command", "service": None}
    elif any((Path(root) / f).exists() for f in COMPOSE_FILES):
        raw = json.loads(run("docker", "compose", "-p", p["project"], "config", "--format", "json", cwd=root))
        svc, target = choose_service(raw, service or conf.get("preview_service"))
        p |= {"kind": "compose", "service": svc}
        model = transform(raw, p["project"], svc, target, p["app_port"])
    else:
        raise PreviewError("起動のしかたがわかりません。compose.yaml を置くか、~/.config/agent-devkit/projects.toml に "
                           'preview_command = "npx vite --host 127.0.0.1 --port $PORT --strictPort" のように書いてください')
    host = tailnet_host()
    if old:
        stop(old, volumes=False)
    with lock():
        others = {q["port"] for q in load_all() if q["id"] != ident} | set(serve_ports())
        p["port"] = pick_port(old and old["port"], others)
        p["url"] = f"https://{host}:{p['port']}/"
        save(p)
    try:
        if model:
            # 環境変数の値が入るので、本人だけが読めるようにする
            write_private(state_dir() / f"{ident}.compose", json.dumps(model))
            if show(*compose(p), "up", "-d", "--build", "--remove-orphans", cwd=state_dir()) != 0:
                raise PreviewError("コンテナを起動できませんでした")
        else:
            env = {"PORT": str(p["app_port"]), "PATH": os.environ["PATH"]}
            start_unit(p, "app", root, env, "bash", "-c", command)
        deadline = time.monotonic() + timeout
        while not answers(p["app_port"]):
            if dead(p):
                raise PreviewError(f"アプリが止まりました。ログの終わり:\n{logs(p)}")
            if time.monotonic() > deadline:
                raise PreviewError(f"{timeout} 秒待っても応答がありません。ログの終わり:\n{logs(p)}")
            time.sleep(1)
        if open_to_others(p["app_port"]):
            raise PreviewError("アプリが localhost 以外でも待ち受けています。127.0.0.1 だけで待ち受けるようにしてください")
        write_private(state_dir() / f"{ident}.caddy", caddyfile(host, p["port"], p["app_port"]))
        caddy = shutil.which("caddy")
        if not caddy:
            raise PreviewError("caddy がありません")
        start_unit(p, "proxy", str(state_dir()), {}, caddy, "run", "--adapter", "caddyfile",
                   "--config", str(state_dir() / f"{ident}.caddy"))
        for _ in range(50):
            if not can_bind(p["port"]):
                break
            time.sleep(0.1)
        else:
            raise PreviewError("中継 (Caddy) を起動できませんでした")
        run("tailscale", "serve", "--bg", f"--https={p['port']}", f"http://127.0.0.1:{p['port']}")
    except BaseException:
        # 途中で止めたときも、動きかけのものを残さない。データは、直してやり直せるよう残す
        with contextlib.suppress(PreviewError):
            stop(p, volumes=False)
        raise
    return p


def running(p: dict) -> bool:
    return active(p, "proxy") and not dead(p)


def gc() -> None:
    """worktree が消えたものを片付け、再起動などで止まったものの公開をやめる。"""
    for p in load_all():
        try:
            if not os.path.isdir(p["root"]):
                stop(p, volumes=True)
                forget(p)
            elif not active(p, "proxy"):
                # up の途中 (まだ中継が無い) のものには触らない
                if time.time() - p["at"] > 3600:
                    serve_off(p["port"])
        except PreviewError as e:
            print(f"{p['root']}: {e}", file=sys.stderr)


def find(root: str) -> dict:
    ident = hashlib.sha256(root.encode()).hexdigest()[:12]
    for p in load_all():
        if p["id"] == ident:
            return p
    raise PreviewError("ここのプレビューはありません")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="agent-devkit-preview", description="開発中の Web アプリを、tailnet の中のブラウザで開けるようにする")
    sub = parser.add_subparsers(dest="action", required=True)
    a = sub.add_parser("up", help="起動して URL を出す (動いていれば作り直す)")
    a.add_argument("--service", help="見せる Compose のサービス (例: web:8000)")
    a.add_argument("--timeout", type=int, default=300, help="応答を待つ秒数")
    a = sub.add_parser("down", help="止めて片付ける")
    a.add_argument("--volumes", action="store_true", help="プレビューのデータベースなどのデータとイメージも消す")
    sub.add_parser("list", help="一覧")
    a = sub.add_parser("logs", help="アプリのログ")
    a.add_argument("-n", type=int, default=100)
    sub.add_parser("gc", help="使えなくなったものを片付ける")
    for s in ("up", "down", "logs"):
        sub.choices[s].add_argument("path", nargs="?", default=".", help="worktree (既定は今の場所)")
    args = parser.parse_args(argv)
    try:
        if args.action == "up":
            print(up(git_root(args.path), args.service, args.timeout)["url"])
        elif args.action == "down":
            p = find(git_root(args.path))
            stop(p, args.volumes)
            if args.volumes or p["kind"] == "command":
                forget(p)
            print("止めました")
        elif args.action == "list":
            for p in load_all():
                print(f"{'動作中' if running(p) else '停止  '}  {p['url']}  {p['root']} ({p['branch']})")
        elif args.action == "logs":
            print(logs(find(git_root(args.path)), args.n))
        else:
            gc()
    except PreviewError as e:
        print(e, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
