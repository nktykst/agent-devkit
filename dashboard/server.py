"""管制ダッシュボードの画面のサーバー (設計書 §6.4)。

- 読み取り専用。127.0.0.1 だけで待ち受け、tailnet へは `tailscale serve` で出す
- 画面を開いている人がいる間だけデータを集める
"""

import asyncio
import contextlib
import json
import logging
import os
import sqlite3
import time
from pathlib import Path

import collect
import trace
import usage_db
import uvicorn
from fastapi import FastAPI
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from starlette.middleware.trustedhost import TrustedHostMiddleware

STATIC = Path(__file__).parent / "static"
AGENTS_EVERY = 3
GIT_EVERY = 15
GITHUB_EVERY = 300
TOKENS_EVERY = 10
HEARTBEAT = 15
GIT_WAIT = 3  # 開いた直後に、プロジェクトの情報を待つ上限

log = logging.getLogger("uvicorn.error")


class Hub:
    """集めたデータの最新の 1 つを持ち、変わったときだけ、つながっている画面に知らせる。"""

    def __init__(self) -> None:
        self.listed: list[dict] | None = None  # projects.toml の中身 (出さないものも含む)
        self.projects: list[dict] = []
        self.projects_error: str | None = None
        self.github: dict[str, dict | None] = {}
        self.payload: dict = {}
        self.data: str | None = None
        self.version = 0
        self.viewers = 0
        self.wake = asyncio.Event()
        self.changed = asyncio.Condition()
        self.git_task: asyncio.Task | None = None
        self.github_task: asyncio.Task | None = None
        self.next_git = 0.0
        self.next_github = 0.0
        self.next_tokens = 0.0
        self.tokens: dict | None = None
        self.sessions: list[dict] = []
        self.alive: set[str] = set()  # 動いているセッションの公開用の ID
        self.sessions_error: str | None = None
        self.opened = 0  # 見る人が 0 になるたびに進む
        self.fresh = False  # projects が、今回開いてから集めたものか
        self.git_failed = False

    async def collect_git(self) -> None:
        opened = self.opened
        try:
            await self.refresh_projects()
            self.git_failed = False
            self.fresh = opened == self.opened
        except Exception:
            log.exception("git の情報を集められません")
            self.git_failed = True  # 次に成功するまで、画面に出し続ける

    async def refresh_projects(self) -> None:
        try:
            self.listed = collect.load_projects()
            self.projects_error = None
        except collect.CollectError as e:
            # 書きかけの projects.toml で画面が空にならないよう、前の一覧で集め続ける
            self.projects_error = str(e)
        listed = self.listed or []
        hidden = {p["path"] for p in listed if p["hidden"]}

        async def one(p: dict) -> dict:
            try:
                info = await collect.project_info(p)
            except Exception:
                # 1 つのプロジェクトの想定外の失敗で、全体の更新を止めない
                log.exception("プロジェクトの情報を取れません")
                info = {**p, "git": True, "worktrees": [], "commits": [], "error": "情報を取れません"}
            info["worktrees"] = [w for w in info["worktrees"] if w["path"] not in hidden]
            return info

        self.projects = list(await asyncio.gather(*(one(p) for p in listed if not p["hidden"])))

    async def refresh_github(self) -> None:
        async def one(p: dict) -> None:
            path = p["path"]
            try:
                self.github[path] = await collect.github_info(path) if p["git"] else None
            except Exception as e:
                log.warning("GitHub の情報を取れません: %r", e)
                # 前の値は残し、古いことがわかるようにする
                self.github[path] = {**(self.github.get(path) or {}), "error": "GitHub の情報を取れません"}

        projects = self.projects
        await asyncio.gather(*(one(p) for p in projects))
        self.github = {p["path"]: self.github[p["path"]] for p in projects}

    async def refresh_tokens(self, projects: list[dict]) -> None:
        def name_of(repo: str) -> str:
            return collect.locate(repo, projects) or collect.OTHER if repo else "不明"

        try:
            self.tokens = await asyncio.to_thread(usage_db.report, name_of)
        except sqlite3.Error as e:
            log.warning("トークン量を読めません: %s", e)
            self.tokens = {"error": "トークン量の記録を読めません"}

    def known(self) -> list[dict]:
        # 同じパスなら hidden を優先
        return [*(p for p in self.listed or [] if p["hidden"]), *self.projects]

    def shown(self) -> dict[str, str]:
        hidden = {p["path"] for p in self.listed or [] if p["hidden"]}
        projects = [p for p in self.projects if p["path"] not in hidden]
        # bare リポジトリや、worktree だけを登録したときは、記録の場所が登録したパスと違う
        trees = {}
        for p in projects:
            around = {w["path"] for w in p["worktrees"] if Path(p["path"]).is_relative_to(w["path"])}
            if around and p["path"] not in around:
                continue  # リポジトリの一部だけを登録している。worktree には、登録していない部分も入る
            for w in p["worktrees"]:
                if w["path"] not in around and not any(Path(w["path"]).is_relative_to(h) for h in hidden):
                    trees[w["path"]] = p["name"]
        return trees | {p["path"]: p["name"] for p in projects}

    async def refresh_sessions(self) -> None:
        try:
            self.sessions = await asyncio.to_thread(trace.recent, self.shown())
            self.sessions_error = None
        except sqlite3.Error as e:
            log.warning("セッションの記録を読めません: %s", e)
            self.sessions, self.sessions_error = [], "セッションの記録を読めません"

    async def trace(self, wanted: str) -> dict | None:
        shown, alive = self.shown(), wanted in self.alive

        def read() -> dict | None:
            events = trace.load(wanted)
            if not events:
                return None
            return trace.public(events, trace.project_of({e["repo"] for e in events}, events[-1]["repo"], shown), alive)

        return await asyncio.to_thread(read)

    async def refresh(self) -> None:
        now = time.monotonic()
        if self.git_task is not None and self.git_task.done():
            self.git_task = None
        if self.git_task is None and now >= self.next_git:
            self.next_git = now + GIT_EVERY
            self.git_task = asyncio.create_task(self.collect_git())
        if not self.fresh and self.git_task is not None:
            # 開いた直後だけ待つ。遅い repo があっても、エージェントの表示は遅らせない
            await asyncio.wait({self.git_task}, timeout=GIT_WAIT)
        new = any(p["path"] not in self.github for p in self.projects)
        if (new or now >= self.next_github) and (self.github_task is None or self.github_task.done()):
            self.github_task = asyncio.create_task(self.refresh_github())
            self.next_github = now + GITHUB_EVERY
        known = self.known()
        if self.fresh and now >= self.next_tokens:
            await self.refresh_tokens(known)
            await self.refresh_sessions()
            self.next_tokens = now + TOKENS_EVERY
        try:
            agents, agents_error = await collect.agents(known), None
            self.alive = {a["id"] for a in agents}  # 取れなかった回は、前の値のままにする
        except collect.CollectError as e:
            log.warning("エージェントの状態を取れません: %s", e)
            agents, agents_error = [], "エージェントの状態を取れません"
        await self.publish(
            {
                "failed": self.git_failed,
                "projects_loading": not self.fresh,
                "agents": agents,
                "agents_error": agents_error,
                "usage": collect.usage(),
                "sessions": [{**s, "alive": s["id"] in self.alive} for s in self.sessions] if self.fresh else [],
                "sessions_error": self.sessions_error,
                "tokens": self.tokens if self.fresh else {"loading": True},
                "projects": [
                    collect.public_project(p, self.github.get(p["path"], {"loading": True})) for p in self.projects
                ] if self.fresh else [],
                "projects_error": self.projects_error,
            }
        )

    async def publish(self, payload: dict) -> None:
        self.payload = payload
        data = json.dumps(payload, ensure_ascii=False)
        if data != self.data:
            async with self.changed:
                self.data = data
                self.version += 1
                self.changed.notify_all()

    async def loop(self) -> None:
        while True:
            await self.wake.wait()
            try:
                await self.refresh()
            except Exception:
                log.exception("データを集められません")
                # ping だけが続いて、古い値が新しく見えるのを防ぐ
                await self.publish({**self.payload, "failed": True})
            if not self.wake.is_set():
                self.forget()  # 集めている間に、見る人がいなくなった
            await asyncio.sleep(AGENTS_EVERY)

    def forget(self) -> None:
        """次に開いた人に、今の値を新しいものとして出さないよう捨てる。"""
        self.data = None
        self.payload = {}
        self.next_git = 0.0
        self.next_tokens = 0.0
        self.opened += 1
        self.fresh = False

    async def stream(self):
        self.viewers += 1
        self.wake.set()
        seen = 0
        try:
            while True:
                try:
                    async with asyncio.timeout(HEARTBEAT):
                        async with self.changed:
                            await self.changed.wait_for(lambda: self.data and self.version > seen)
                except TimeoutError:
                    # 画面は、これが途切れたことで切断に気づく
                    yield "event: ping\ndata: {}\n\n"
                    continue
                seen = self.version
                yield f"data: {self.data}\n\n"
        finally:
            self.viewers -= 1
            if self.viewers == 0:
                self.wake.clear()
                self.forget()


def create_app() -> FastAPI:
    hub = Hub()

    @contextlib.asynccontextmanager
    async def lifespan(_: FastAPI):
        task = asyncio.create_task(hub.loop())
        yield
        for t in (task, hub.git_task, hub.github_task):
            if t is not None:
                t.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await t

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.hub = hub

    @app.middleware("http")
    async def headers(request, call_next):
        response = await call_next(request)
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
            "img-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
        )
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Cache-Control"] = "no-store"
        return response

    # DNS rebinding で、よそのページから localhost の API を読まれないようにする
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "*.ts.net"])

    files = {"/": "index.html", "/app.js": "app.js", "/style.css": "style.css"}
    for route, name in files.items():
        app.add_api_route(route, lambda name=name: FileResponse(STATIC / name), response_class=FileResponse)

    @app.get("/trace/{wanted}")
    async def session_trace(wanted: str):
        if not trace.PUBLIC_ID.fullmatch(wanted):
            return JSONResponse({"error": "見つかりません"}, 404)
        if not hub.fresh:
            # どのプロジェクトを見せてよいか、まだわからない
            return JSONResponse({"error": "準備中です。少し待って開き直してください"}, 503)
        try:
            found = await hub.trace(wanted)
        except sqlite3.Error:
            return JSONResponse({"error": "記録を読めません"}, 503)
        return JSONResponse(found) if found else JSONResponse({"error": "記録が見つかりません"}, 404)

    @app.get("/events")
    async def events():
        return StreamingResponse(hub.stream(), media_type="text/event-stream")

    return app


if __name__ == "__main__":
    uvicorn.run(
        create_app(),
        host="127.0.0.1",
        port=int(os.environ.get("AGENT_DEVKIT_DASHBOARD_PORT", "8790")),
        access_log=False,
        server_header=False,
        timeout_graceful_shutdown=2,
    )
