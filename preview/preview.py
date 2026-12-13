"""開発中の Web アプリを起動し、tailnet の中のブラウザ (PC、スマホ) で開けるようにする (設計書 §3.2 の 5)。

ブラウザ → tailscale serve (HTTPS) → Caddy (127.0.0.1) → アプリ (127.0.0.1)

Caddy は、アプリから見て localhost で開いているように Host などを書き換える。開発サーバーの多くは
localhost 以外の Host を断るので、アプリの設定を変えずに済むようにするため。
"""

import argparse
import contextlib
import fcntl
import hashlib
import http.client
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
import tomllib
import urllib.error
import urllib.request
from pathlib import Path

PORTS = range(9100, 9200)  # 外に見せるポート。tailscale serve と Caddy が同じ番号を使う
# アプリのポートは、これを足したもの。OS が一時的に配る範囲だと、アプリが止まった後に別のものが使い、公開されうる
APP_OFFSET = 10000
WAIT = 10  # 定期の片付けと重なったときに待つ秒数
MISSING_DAYS = 14  # worktree が見えないだけのとき、データを消すまでの日数
# 画面ではないことが明らかなポート (データベースなど)
NOT_WEB = {1433, 1521, 3306, 5432, 5672, 6379, 9042, 9200, 9300, 11211, 27017}
# データベースのファイルの場所。ホストの場所をそのまま使うと、普段の起動と同じファイルを開いて壊れる
DATA_DIRS = {"/var/lib/mysql", "/var/lib/mariadb", "/var/lib/postgresql", "/var/lib/postgresql/data", "/data/db", "/data",
             "/bitnami/mysql", "/bitnami/mariadb", "/bitnami/postgresql", "/usr/share/elasticsearch/data"}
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
    """ポートを選ぶ間のロック。"""
    with (state_dir() / "all.lock").open("w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


class Busy(PreviewError):
    pass


@contextlib.contextmanager
def own(ident: str, wait: float = 0):
    """1 つの worktree への操作が重ならないようにする。"""
    deadline = time.monotonic() + wait
    with (state_dir() / f"{ident}.lock").open("w") as f:
        while True:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError as e:
                if time.monotonic() >= deadline:
                    raise Busy("このプレビューは、別の操作 (起動など) の途中です。終わるのを待ってください") from e
                time.sleep(0.2)
        try:
            yield f.fileno()
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)  # 渡した先に常駐するものがいても、ここで外す


def ident_of(root: str) -> str:
    return hashlib.sha256(root.encode()).hexdigest()[:12]


# ---- 外のコマンド ----


def run(*cmd: str, cwd: str | Path | None = None, check: bool = True, timeout: int = 180) -> str:
    try:
        r = subprocess.run(cmd, cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError as e:
        raise PreviewError(f"{cmd[0]} がありません") from e
    except subprocess.TimeoutExpired as e:
        said = b"".join(x if isinstance(x, bytes) else x.encode() for x in (e.stdout, e.stderr) if x).decode(errors="replace")
        raise PreviewError(f"{' '.join(cmd[:4])} が {timeout} 秒で終わりません:\n{said.strip()[-2000:]}") from e
    if check and r.returncode != 0:
        raise PreviewError(f"{' '.join(cmd[:4])} が失敗しました:\n{(r.stderr or r.stdout).strip()[-2000:]}")
    return r.stdout


def show(*cmd: str, cwd: str | Path | None = None, held: int) -> int:
    """出力をそのまま見せる。ロックも渡し、自分だけが kill されても、cmd が終わるまで片付けが始まらないようにする。"""
    p = subprocess.Popen(cmd, cwd=cwd, stdin=subprocess.DEVNULL, stdout=sys.stderr, pass_fds=(held,))
    try:
        return p.wait()
    except BaseException:
        # すぐに kill すると、頼み終えたコンテナの作成が、片付けの後に終わることがある
        p.terminate()
        try:
            p.wait(20)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait()
        raise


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
        *(f"--setenv={k}={v}" for k, v in env.items()), "--", *(c.replace("$", "$$") for c in cmd))  # systemd に展開させない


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
        if port not in others and can_bind(port) and can_bind(port + APP_OFFSET):
            return port
    raise PreviewError("空いているポートがありません。agent-devkit-preview list で、使っていないものを止めてください")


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


def full_name(image: str) -> str:
    return image if "@" in image or ":" in image.rsplit("/", 1)[-1] else f"{image}:latest"


def transform(model: dict, project: str, service: str, target: int, app_port: int, notes: list[str]) -> dict:
    """docker compose config の結果を、ほかの worktree や普段の起動とぶつからない形にする。"""
    model = json.loads(json.dumps(model))
    model["name"] = project
    services = model.get("services") or {}
    volumes = model["volumes"] = model.get("volumes") or {}
    built: dict[str, str] = {}  # 元のイメージ名 → 作るサービス
    for name, s in services.items():
        if "build" in s and s.get("image"):
            built.setdefault(full_name(s["image"]), name)
    for name, s in services.items():
        if s.get("network_mode") == "host":
            raise PreviewError(f"{name} は network_mode: host なので、ポートを閉じられません")
        outside = [str(s.get(k) or "") for k in ("network_mode", "ipc", "pid")] + [str(v) for v in s.get("volumes_from") or []]
        if any(v.startswith("container:") for v in outside) or s.get("external_links"):
            raise PreviewError(f"{name} は、この Compose の外のコンテナを使うので、起動しません。ほかの環境のデータに触るおそれがあります")
        for key in ("container_name", "ports", "profiles"):  # 見せるもの以外は、ホストに出さない
            s.pop(key, None)
        s.pop("restart", None)  # 再起動の後に、勝手に動き出さない
        (s.get("deploy") or {}).pop("restart_policy", None)
        ours = "build" in s or full_name(s.get("image") or "") in built  # 自分で作るアプリのイメージを使う
        if "build" in s:
            # 別の worktree や普段のイメージを上書きしない。名前は Compose が「プロジェクト-サービス」にする
            s.pop("image", None)
            s["build"].pop("tags", None)
        elif full_name(s.get("image") or "") in built:
            s.update(image=f"{project}-{built[full_name(s['image'])]}", pull_policy="never")
        # /data は、自分で作るアプリでは素材などの置き場所にも使う
        separate = DATA_DIRS - {"/data"} if ours else DATA_DIRS
        for n, v in enumerate(s.get("volumes") or []):
            if v.get("type") == "bind" and not v.get("read_only") and v["target"].rstrip("/") in separate:
                s["volumes"][n] = {"type": "volume", "source": f"preview-data-{name}-{n}", "target": v["target"]}
                volumes[f"preview-data-{name}-{n}"] = {}
                notes.append(f"{name} の {v['target']} は、ホストの {v.get('source')} の代わりに、プレビュー専用のデータを使います")
    web = services[service]
    web.pop("scale", None)  # ポートは 1 つなので、1 つだけ動かす
    (web.get("deploy") or {}).pop("replicas", None)
    web["ports"] = [
        {"mode": "ingress", "host_ip": "127.0.0.1", "target": target, "published": str(app_port), "protocol": "tcp"}]
    for name, v in volumes.items():
        opts = (v or {}).get("driver_opts") or {}
        if opts.get("device") and opts.get("type") != "tmpfs":
            raise PreviewError(f"ボリューム {name} は、決まった場所 ({opts['device']}) を使うので、起動しません。ほかの環境のデータに触るおそれがあります")
    for name, v in (model.get("networks") or {}).items():
        if v and v.get("driver") in ("macvlan", "ipvlan", "host"):
            raise PreviewError(f"ネットワーク {name} は {v['driver']} で、外から直接つながるので、起動しません")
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


def has_compose(p: dict) -> bool:
    return (state_dir() / f"{p['id']}.compose").exists()


def close(p: dict) -> None:
    """公開をやめる。できなければ失敗にする (記録を残し、後でやり直せるように)。"""
    run("systemctl", "--user", "stop", unit(p, "proxy"), check=False)
    serve_off(p["port"])


def stop(p: dict, volumes: bool) -> None:
    """公開をやめ、動いているものを止める。記録は残す。"""
    failed = None
    try:
        close(p)
    except PreviewError as e:
        failed = e  # コンテナは止めておく
    run("systemctl", "--user", "stop", unit(p, "app"), check=False)
    if has_compose(p):  # preview_command に切り替えた後でも、前のコンテナとデータを片付ける
        run(*compose(p), "rm", "-sfv", cwd=state_dir(), check=False)  # 名前の無いボリュームは、down では残る
        run(*compose(p), "down", "--remove-orphans", *(["--volumes", "--rmi", "local"] if volumes else []), cwd=state_dir())
    if failed:
        raise PreviewError(f"公開をやめられませんでした。もう一度 down してください: {failed}")
    p["state"] = "stopped"
    save(p)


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
    except (OSError, ValueError, http.client.HTTPException):
        return False
    return True


def dead(p: dict) -> bool:
    if p["kind"] == "command":
        return not active(p, "app")
    try:
        return not run(*compose(p), "ps", "-q", "--status", "running", p["service"], cwd=state_dir()).strip()
    except PreviewError:
        return can_bind(p["app_port"])  # docker に聞けない。待ち受けているものがあれば、動いているとみなす


def logs(p: dict, lines: int = 60) -> str:
    if p["kind"] == "compose":
        return run(*compose(p), "logs", "--no-color", "--tail", str(lines), cwd=state_dir(), check=False)
    return run("journalctl", "--user", "-u", unit(p, "app"), "-n", str(lines), "-o", "cat", "--no-pager", check=False)


def up(root: str, service: str | None, timeout: int) -> dict:
    with own(ident_of(root), WAIT) as held:
        return start(root, service, timeout, held)


def start(root: str, service: str | None, timeout: int, held: int) -> dict:
    main = main_root(root)
    conf = settings(root, main)
    ident = ident_of(root)
    old = next((p for p in load_all() if p["id"] == ident), None)
    name = re.sub(r"[^a-z0-9]+", "-", os.path.basename(main).lower()).strip("-") or "app"
    p = {"id": ident, "root": root, "main": main, "state": "starting", "branch": run("git", "-C", root, "branch", "--show-current").strip(),
         "project": f"preview-{name}-{ident}"}
    command = conf.get("preview_command")
    if command and not service:
        p |= {"kind": "command", "service": None}
    elif any((Path(root) / f).exists() for f in COMPOSE_FILES):
        raw = json.loads(run("docker", "compose", "-p", p["project"], "config", "--format", "json", cwd=root))
        svc, target = choose_service(raw, service or conf.get("preview_service"))
        p |= {"kind": "compose", "service": svc}
        transform(raw, p["project"], svc, target, 0, [])  # 起動できないものなら、前のを止める前にわかるように
    else:
        raise PreviewError("起動のしかたがわかりません。compose.yaml を置くか、~/.config/agent-devkit/projects.toml に "
                           'preview_command = "npx vite --host 127.0.0.1 --port $PORT --strictPort" のように書いてください')
    notes: list[str] = []
    host = tailnet_host()
    if old:
        stop(old, volumes=False)
    with lock():
        others = {q["port"] for q in load_all() if q["id"] != ident} | set(serve_ports())
        p["port"] = pick_port(old and old["port"], others)
        p["app_port"] = p["port"] + APP_OFFSET
        p["url"] = f"https://{host}:{p['port']}/"
        save(p)
    try:
        if p["kind"] == "compose":
            model = transform(raw, p["project"], svc, target, p["app_port"], notes)
            # 環境変数の値が入るので、本人だけが読めるようにする
            write_private(state_dir() / f"{ident}.compose", json.dumps(model))
            env_file = ["--env-file", f"{root}/.env"] if (Path(root) / ".env").is_file() else []  # secrets の environment が使う
            if show(*compose(p), *env_file, "up", "-d", "--build", "--remove-orphans", cwd=state_dir(), held=held) != 0:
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
        # tailnet で HTTPS が有効でないと、有効にする URL を出して待ち続ける
        run("tailscale", "serve", "--bg", f"--https={p['port']}", f"http://127.0.0.1:{p['port']}", timeout=30)
        p["state"] = "up"
        save(p)
    except BaseException:
        # 途中で止めたときも、動きかけのものを残さない。データは、直してやり直せるよう残す
        for s in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
            signal.signal(s, signal.SIG_IGN)
        with contextlib.suppress(PreviewError):
            stop(p, volumes=False)
        raise
    for note in notes:
        print(note, file=sys.stderr)
    return p


def running(p: dict) -> bool:
    return active(p, "proxy") and not dead(p)


def removed(p: dict) -> bool:
    """worktree が本当に消されたか。移動の途中や、ディスクが見えないだけのときは False。"""
    main = p.get("main")
    if not main or main == p["root"] or not os.path.isdir(main):
        return False
    try:
        # main の .git を名指しする。空のマウントポイントだと、その外側のリポジトリの一覧を見てしまう
        listed = run("git", "--git-dir", f"{main}/.git", "worktree", "list", "--porcelain", "-z")
    except PreviewError:
        return False
    trees = [x.removeprefix("worktree ") for x in listed.split("\0") if x.startswith("worktree ")]
    return os.path.realpath(p["root"]) not in {os.path.realpath(t) for t in trees}


def tidy(p: dict) -> None:
    if not os.path.isdir(p["root"]):
        since = p.setdefault("missing", int(time.time()))
        if removed(p) or time.time() - since > MISSING_DAYS * 86400:
            stop(p, volumes=True)
            forget(p)
        elif p["state"] != "stopped":
            stop(p, volumes=False)
        else:
            save(p)
        return
    if p.pop("missing", None):
        save(p)
    if p["state"] == "starting":  # 起動の途中で kill された (動いている最中なら、ロックで飛ばしている)
        stop(p, volumes=False)
    elif p["state"] == "up" and dead(p):
        close(p)  # 空いたポートを別のものが使うと、それが公開される。ログを見られるよう、コンテナは残す
    elif p["state"] == "up" and not active(p, "proxy"):
        stop(p, volumes=False)


def gc() -> None:
    """worktree が消えたものを片付け、止まったものの公開をやめる。"""
    for found in load_all():
        try:
            with own(str(found["id"])):
                for p in load_all():  # 待つ間に変わったかもしれない
                    if p["id"] == found["id"]:
                        tidy(p)
        except Busy:
            pass
        except Exception as e:  # 1 つの失敗で、ほかの片付けを止めない
            print(f"{found.get('root')}: {e!r}", file=sys.stderr)


def find(root: str) -> dict:
    for p in load_all():
        if p["id"] == ident_of(root):
            return p
    raise PreviewError("ここのプレビューはありません")


def interrupted(number: int, _frame) -> None:
    raise SystemExit(128 + number)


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
            for number in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
                if signal.getsignal(number) != signal.SIG_IGN:  # nohup で起動したときは、そのまま
                    signal.signal(number, interrupted)
            print(up(git_root(args.path), args.service, args.timeout)["url"])
        elif args.action == "down":
            root = git_root(args.path)
            with own(ident_of(root), WAIT):
                p = find(root)
                stop(p, args.volumes)
                if args.volumes or not has_compose(p):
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
