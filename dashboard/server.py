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
        self.projects: list[dict] = []
        self.projects_error: str | None = None
        self.github: dict[str, dict | None] = {}
        self.data: str | None = None
        self.version = 0
        self.viewers = 0
        self.wake = asyncio.Event()
        self.changed = asyncio.Condition()
        self.github_task: asyncio.Task | None = None
        self.next_git = 0.0
        self.next_github = 0.0

    async def refresh_projects(self) -> None:
        try:
            listed = collect.load_projects()
            self.projects_error = None
        except collect.CollectError as e:
            # 書きかけの projects.toml で画面が空にならないよう、前の一覧を残す
            self.projects_error = str(e)
            return
        self.projects = list(await asyncio.gather(*(collect.project_info(p) for p in listed)))

    async def refresh_github(self) -> None:
        async def one(path: str) -> None:
            try:
                self.github[path] = await collect.github_info(path)
            except (collect.CollectError, KeyError, TypeError, AttributeError) as e:
                log.warning("GitHub の情報を取れません: %s", e)
                # 前の値は残し、古いことがわかるようにする
                self.github[path] = {**(self.github.get(path) or {}), "error": "GitHub の情報を取れません"}

        paths = [p["path"] for p in self.projects]
        await asyncio.gather(*(one(p) for p in paths))
        self.github = {p: self.github[p] for p in paths}

    async def refresh(self) -> None:
        now = time.monotonic()
        if now >= self.next_git:
            await self.refresh_projects()
            self.next_git = time.monotonic() + GIT_EVERY
        if now >= self.next_github and (self.github_task is None or self.github_task.done()):
            self.github_task = asyncio.create_task(self.refresh_github())
            self.next_github = now + GITHUB_EVERY
        try:
            agents, agents_error = await collect.agents(self.projects), None
        except collect.CollectError as e:
            log.warning("エージェントの状態を取れません: %s", e)
            agents, agents_error = [], "エージェントの状態を取れません"
        data = json.dumps(
            {
                "agents": agents,
                "agents_error": agents_error,
                "usage": collect.usage(),
                "projects": [collect.public_project(p, self.github.get(p["path"])) for p in self.projects],
                "projects_error": self.projects_error,
            },
            ensure_ascii=False,
        )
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
            await asyncio.sleep(AGENTS_EVERY)

    async def stream(self):
        self.viewers += 1
        self.wake.set()
        seen = 0
        try:
            while True:
                try:
                    async with asyncio.timeout(HEARTBEAT):
                        async with self.changed:
                            await self.changed.wait_for(lambda: self.version > seen)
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


def create_app() -> FastAPI:
    hub = Hub()

    @contextlib.asynccontextmanager
    async def lifespan(_: FastAPI):
        task = asyncio.create_task(hub.loop())
        yield
        for t in (task, hub.github_task):
            if t is not None:
                t.cancel()
                with contextlib.suppress(asyncio.CancelledError):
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
