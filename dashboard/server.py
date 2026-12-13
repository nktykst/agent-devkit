"""管制ダッシュボードの画面のサーバー (設計書 §6.4)。

- 読み取り専用。127.0.0.1 だけで待ち受け、tailnet へは `tailscale serve` で出す
- 画面を開いている人がいる間だけデータを集める
"""

import asyncio
import contextlib
import json
import logging
import os
import time
from pathlib import Path

import collect
import uvicorn
from fastapi import FastAPI
from fastapi.responses import FileResponse, StreamingResponse
from starlette.middleware.trustedhost import TrustedHostMiddleware

STATIC = Path(__file__).parent / "static"
AGENTS_EVERY = 3
GIT_EVERY = 15
GITHUB_EVERY = 300
HEARTBEAT = 15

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

    async def refresh(self) -> None:
        now = time.monotonic()
        if self.git_task is not None and self.git_task.done():
            task, self.git_task = self.git_task, None
            task.result()
        if self.git_task is None and now >= self.next_git:
            self.next_git = now + GIT_EVERY
            self.git_task = asyncio.create_task(self.refresh_projects())
            if self.listed is None:
                await self.git_task  # 最初だけ待つ。あとは、遅い repo でエージェントの表示を遅らせない
        new = any(p["path"] not in self.github for p in self.projects)
        if (new or now >= self.next_github) and (self.github_task is None or self.github_task.done()):
            self.github_task = asyncio.create_task(self.refresh_github())
            self.next_github = now + GITHUB_EVERY
        hidden = [p for p in self.listed or [] if p["hidden"]]
        try:
            agents, agents_error = await collect.agents([*self.projects, *hidden]), None
        except collect.CollectError as e:
            log.warning("エージェントの状態を取れません: %s", e)
            agents, agents_error = [], "エージェントの状態を取れません"
        await self.publish(
            {
                "failed": False,
                "agents": agents,
                "agents_error": agents_error,
                "usage": collect.usage(),
                "projects": [
                    collect.public_project(p, self.github.get(p["path"], {"loading": True})) for p in self.projects
                ],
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
