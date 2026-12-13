"""OpenTelemetry のメトリクスの受け口 (設計書 §6.2、§6.4)。

- 127.0.0.1 だけで待ち受け、`tailscale serve` では出さない。画面とは別のプロセスにする
- 送られてくる属性にはメールアドレスなども入っている。保存するのは、日、セッション、モデル、
  メインかサブエージェントか、トークンの種類、量だけ
"""

import asyncio
import contextlib
import datetime
import hashlib
import hmac
import json
import logging
import math
import os
import re
import sqlite3
import time
from pathlib import Path

import collect
import trace
import usage_db
import uvicorn
from fastapi import FastAPI, Request, Response
from starlette.middleware.trustedhost import TrustedHostMiddleware

MAX_BODY = 4 * 1024 * 1024
TICK = 5
EVENTS = {"SessionStart", "UserPromptSubmit", "PreToolUse", "PostToolUse", "PostToolUseFailure", "PermissionRequest",
          "Stop", "StopFailure", "SubagentStart", "SubagentStop", "SessionEnd"}
MAX_VALUE = 1e12  # 1 点の値の上限。壊れた値で合計を無限大にしない
SESSION_ID = re.compile(r"[A-Za-z0-9_-]{1,100}")

log = logging.getLogger("uvicorn.error")


def token_file() -> Path:
    return Path.home() / ".secrets" / "dashboard-ingest"


def parse(body: dict) -> list[tuple]:
    """OTLP の JSON から (日, セッション, モデル, 出どころ, 種類, 量) を取り出す。"""
    rows = []
    for resource in body.get("resourceMetrics", []):
        for scope in resource.get("scopeMetrics", []):
            for metric in scope.get("metrics", []):
                name = metric.get("name")
                if name not in ("claude_code.token.usage", "claude_code.cost.usage"):
                    continue
                data = metric.get("sum", {})
                if data.get("aggregationTemporality") not in (1, "AGGREGATION_TEMPORALITY_DELTA"):
                    # 累積の値を足すと何重にも数えてしまう
                    log.warning("delta でないメトリクスを捨てました: %s", name)
                    continue
                for point in data.get("dataPoints", []):
                    attrs = {a["key"]: a.get("value", {}).get("stringValue") for a in point.get("attributes", [])}
                    session = attrs.get("session.id") or ""
                    kind = "cost" if name == "claude_code.cost.usage" else attrs.get("type")
                    # int64 は、JSON では文字列でもよいことになっている
                    value = float(point.get("asDouble", point.get("asInt", 0)))
                    if not SESSION_ID.fullmatch(session) or kind not in usage_db.KINDS:
                        continue
                    if not math.isfinite(value) or not 0 < value <= MAX_VALUE:
                        continue
                    day = datetime.date.fromtimestamp(int(point["timeUnixNano"]) / 1e9).isoformat()
                    model = (attrs.get("canonical_model") or attrs.get("model") or "不明")[:100]
                    source = (attrs.get("query_source") or "不明")[:40]
                    rows.append((day, session, model, source, kind, value))
    return rows


def registered(cwd: str, projects: list[dict]) -> str | None:
    """cwd を含む、projects.toml に登録されたパスのうち一番深いもの (出さないものも含む)。"""
    real = Path(os.path.realpath(cwd))
    paths = {p["path"] for p in projects}
    for d in (real, *real.parents):
        if str(d) in paths:
            return str(d)
        if (d / ".git").exists():
            return None  # 登録したディレクトリの中の、別のリポジトリか worktree
    return None


def parse_event(line: str) -> dict | None:
    """hud-event の 1 行。書きかけなどで壊れた行は None。"""
    try:
        e = json.loads(line)
        at = float(e["at"])
        session, event = e["session"], e["event"]
        dur = None if e.get("dur") is None else float(e["dur"])
        ok = SESSION_ID.fullmatch(session) and event in EVENTS and math.isfinite(at)
    except (ValueError, KeyError, TypeError, OverflowError, RecursionError):
        return None
    if not ok:
        return None
    # データベースに入らない文字 (単独のサロゲート、NUL) を除く
    text = {k: str(e.get(k) or "")[:200].encode("utf-8", "replace").decode().replace("\0", "")
            for k in ("tool", "tool_use", "agent", "agent_type", "source")}
    cwd = e.get("cwd")
    if not isinstance(cwd, str) or not cwd.startswith("/") or "\0" in cwd:
        cwd = ""
    cwd = cwd.encode("utf-8", "replace").decode()
    return {"session": session, "at": at, "event": event, "dur": dur, "interrupted": int(e.get("interrupted") is True),
            "cwd": cwd, **text}


async def repo_of(cwd: str) -> str | None:
    """worktree を消した後も結びつくよう、元のリポジトリのパスにする。git でなければ cwd のまま。"""
    real = Path(os.path.realpath(cwd))
    if not any((d / ".git").exists() for d in (real, *real.parents)):
        return str(real)
    try:
        common = (await collect.git(cwd, "rev-parse", "--path-format=absolute", "--git-common-dir")).strip()
        if os.path.basename(common) == ".git":
            return os.path.realpath(os.path.dirname(common))
        return os.path.realpath((await collect.git(cwd, "rev-parse", "--show-toplevel")).strip())
    except collect.CollectError:
        return None  # 一時的な失敗かもしれないので、覚えずに後で引き直す


class Ingest:
    def __init__(self) -> None:
        self.db = usage_db.open_rw()
        self.repos: dict[str, str] = {}  # cwd → 元のリポジトリ
        self.projects: list[dict] = []
        self.retries = 0
        self.span: int | None = None

    async def session_repo(self, session: str) -> str | None:
        """hud-event の記録から、セッションの今の場所を引く。

        登録されたパスの中なら、そのパスにする。リポジトリの根に丸めると、サブディレクトリや
        worktree ごとの登録 (出さないものを含む) を区別できなくなる。
        """
        file = collect.usage_file().parent / "sessions" / f"{session}.json"
        try:
            cwd = json.loads(file.read_text()).get("cwd")
        except (OSError, ValueError, AttributeError):
            return None
        return await self.place(cwd)

    async def place(self, cwd) -> str | None:
        if not isinstance(cwd, str) or not cwd.startswith("/"):
            return None
        with contextlib.suppress(collect.CollectError):  # 書きかけなら、前の一覧を使う
            self.projects = collect.load_projects()
        if found := registered(cwd, self.projects):
            return found
        if cwd not in self.repos:
            repo = await repo_of(cwd)
            if repo is None:
                return None
            self.repos[cwd] = repo
        return self.repos[cwd]

    async def receive(self, raw: bytes) -> None:
        rows = parse(json.loads(raw))
        if not rows:
            return
        repos = {s: await self.session_repo(s) or "" for s in {r[1] for r in rows}}
        usage_db.add(self.db, hashlib.sha256(raw).hexdigest(), rows, repos, time.time())

    async def take_events(self) -> None:
        """hud-event が溜めたイベントを取り込む。

        名前を変えてから次の回で読む。変える直前に開いた hook が、書き終わるのを待つため。
        """
        spool = collect.usage_file().parent / "events.jsonl"
        taken = spool.with_name("events.taken.jsonl")
        if taken.exists():
            found = [e for line in taken.read_text(errors="replace").split("\n") if line and (e := parse_event(line))]
            places = {"": ""}
            for cwd in {e["cwd"] for e in found} - {""}:
                try:
                    places[cwd] = await self.place(cwd)
                except (OSError, ValueError):
                    places[cwd] = ""
            if None in places.values() and self.retries < 3:
                self.retries += 1  # git の一時的な失敗。次の回でやり直す
                return
            self.retries = 0
            rows = [tuple({**e, "repo": places[e["cwd"]] or ""}[c] for c in trace.COLUMNS) for e in found]
            trace.add(self.db, rows)  # 消す前に落ちても、同じ行は 2 度入らない
            taken.unlink()
        trace.expire(self.db, time.time())
        with contextlib.suppress(FileNotFoundError):
            spool.rename(taken)

    async def tick(self) -> None:
        """動いていた時間を記録し、プロジェクトのわからない分を引き直す。"""
        now = time.time()
        with self.db:
            if self.span is None:
                boot = now - float(Path("/proc/uptime").read_text().split()[0])
                self.span = self.db.execute("INSERT INTO uptime (start, end, boot) VALUES (?, ?, ?)", (now, now, boot)).lastrowid
            else:
                self.db.execute("UPDATE uptime SET end = ? WHERE id = ?", (now, self.span))
        for session in usage_db.unknown_sessions(self.db):
            if repo := await self.session_repo(session):
                usage_db.resolve(self.db, session, repo)

    async def loop(self) -> None:
        while True:
            try:
                await self.tick()
            except Exception:
                log.exception("記録を更新できません")
            try:
                await self.take_events()
            except Exception:
                log.exception("イベントを取り込めません")
            await asyncio.sleep(TICK)


def create_app(token: str) -> FastAPI:
    if len(token) < 16:
        raise ValueError("受け口のトークンが短すぎます")
    expected = f"Bearer {token}".encode()

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.ingest = ingest = Ingest()
        task = asyncio.create_task(ingest.loop())
        yield
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        ingest.db.close()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])

    @app.post("/v1/metrics")
    async def metrics(request: Request) -> Response:
        if not hmac.compare_digest(request.headers.get("authorization", "").encode(), expected):
            return Response(status_code=401)
        raw = b""
        async for chunk in request.stream():
            raw += chunk
            if len(raw) > MAX_BODY:
                return Response(status_code=413)
        try:
            await request.app.state.ingest.receive(raw)
        except (ValueError, KeyError, TypeError, AttributeError, OverflowError, OSError, RecursionError) as e:
            log.warning("読めないメトリクスです: %s", type(e).__name__)
            return Response(status_code=400)
        except sqlite3.Error as e:
            log.warning("記録できません: %s", e)
            return Response(status_code=503)  # 送る側が送り直す
        return Response("{}", media_type="application/json")

    return app


if __name__ == "__main__":
    uvicorn.run(
        create_app(token_file().read_text().strip()),
        host="127.0.0.1",
        port=int(os.environ.get("AGENT_DEVKIT_INGEST_PORT", "8791")),
        access_log=False,
        server_header=False,
        timeout_graceful_shutdown=2,
    )
