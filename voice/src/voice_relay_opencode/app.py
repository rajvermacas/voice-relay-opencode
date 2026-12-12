"""The HTTP side of the voice server.

Linked OpenCode sessions use the /session routes with an x-opencode-session header. The voice agent and the
voice window drive sessions through the /control routes. Every route needs the token but /health and the pages
with their scripts, which hold no secret.
"""

from __future__ import annotations

import asyncio
import hmac
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import TYPE_CHECKING, Any

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse

from voice_relay_opencode import pages
from voice_relay_opencode import settings as settings_module
from voice_relay_opencode.bridge import REPORTS, Bridge, UnknownSession
from voice_relay_opencode.checks import problems
from voice_relay_opencode.config import SERVICE
from voice_relay_opencode.launcher import Launcher
from voice_relay_opencode.pages import Opener

if TYPE_CHECKING:  # the voice pipeline loads Pipecat and its models; tests of the bridge do without it
    from voice_relay_opencode.voice import Voice

SESSION_HEADER = "x-opencode-session"
POLL_SECONDS = 25.0
LOCAL_HOSTS = {"127.0.0.1", "localhost"}


def create_app(
    bridge: Bridge,
    token: str,
    *,
    poll: float = POLL_SECONDS,
    quit: Callable[[], None] = lambda: None,
    voice: Voice | None = None,
    launcher: Launcher | None = None,
    opener: Opener | None = None,
) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=_lifespan(voice))

    @app.middleware("http")
    async def guard(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        # The Host check stops DNS rebinding: a website that resolves its own name to 127.0.0.1.
        if request.url.hostname not in LOCAL_HOSTS:
            return Response(status_code=403)
        given = request.headers.get("authorization", "")
        public = request.method == "GET" and _public(request.url.path)
        if not public and not hmac.compare_digest(given.encode(), f"Bearer {token}".encode()):
            return Response(status_code=401)
        return await call_next(request)

    @app.exception_handler(UnknownSession)
    async def unknown(request: Request, error: UnknownSession) -> Response:
        # A session id the server does not know asks the plugin to link again; a name the agent got wrong is a 404.
        status = 409 if request.url.path.startswith("/session/") else 404
        return JSONResponse({"error": str(error)}, status_code=status)

    _session_routes(app, bridge, poll)
    _control_routes(app, bridge, quit)

    @app.post("/session/claim")
    async def claim(request: Request) -> dict[str, bool]:
        """Asks whether this server opened the session, so its plugin links it without a /voice-relay."""
        cwd = _text(await _body(request), "cwd")
        return {"claimed": launcher is not None and launcher.claim(_session_id(request), cwd)}

    if voice is not None:
        _voice_routes(app, voice)
    _page_routes(app, voice, opener)

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"service": SERVICE}

    return app


def _session_routes(app: FastAPI, bridge: Bridge, poll: float) -> None:
    @app.post("/session/link")
    async def link(request: Request) -> dict[str, Any]:
        """Links the session and says what keeps the voice from working, for the plugin to show in OpenCode."""
        body = await _body(request)
        name = bridge.link(_session_id(request), _text(body, "name"), _text(body, "cwd"))
        return {"name": name, "problems": await problems()}

    @app.post("/session/unlink", status_code=204)
    async def unlink(request: Request) -> None:
        bridge.unlink(_session_id(request))

    @app.get("/session/next")
    async def next_command(request: Request) -> Response:
        command = await bridge.next(_session_id(request), poll)
        return Response(status_code=204) if command is None else JSONResponse(command)

    @app.post("/session/report", status_code=204)
    async def report(request: Request) -> None:
        body = await _body(request)
        kind = _text(body, "kind")
        if kind not in REPORTS:
            raise HTTPException(400, f"kind: expected one of {', '.join(REPORTS)}")
        bridge.report(_session_id(request), kind, _text(body, "text"))  # type: ignore[arg-type]

    @app.post("/session/history", status_code=204)
    async def history(request: Request) -> None:
        bridge.deliver_history(_session_id(request), _text(await _body(request), "history"))


def _control_routes(app: FastAPI, bridge: Bridge, quit: Callable[[], None]) -> None:
    @app.get("/control/state")
    async def state() -> dict[str, Any]:
        return {"sessions": bridge.state()}

    @app.post("/control/task")
    async def task(request: Request) -> dict[str, str]:
        body = await _body(request)
        return {"session": bridge.send_task(_text(body, "session"), _text(body, "text"))}

    @app.post("/control/abort")
    async def abort(request: Request) -> dict[str, str]:
        return {"session": bridge.abort(_text(await _body(request), "session"))}

    @app.post("/control/history")
    async def history(request: Request) -> dict[str, str]:
        try:
            return {"history": await bridge.history(_text(await _body(request), "session"))}
        except TimeoutError:
            raise HTTPException(504, "the session did not send its history in time") from None

    @app.post("/control/quit", status_code=204)
    async def stop() -> None:
        quit()


def _voice_routes(app: FastAPI, voice: Voice) -> None:
    @app.post("/voice/offer")
    async def offer(request: Request) -> Response:
        answer = await voice.offer(await _body(request))
        return Response(status_code=204) if answer is None else JSONResponse(answer)


def _page_routes(app: FastAPI, voice: Voice | None, opener: Opener | None) -> None:
    @app.get("/voice")
    @app.get("/settings")
    async def show(request: Request) -> Response:
        return HTMLResponse(pages.page(request.url.path.strip("/")), headers=pages.HEADERS)

    @app.get("/favicon.ico", status_code=204)
    async def favicon() -> None:
        """Browsers ask for it on every page; an empty answer keeps their consoles free of 401s."""

    @app.get("/assets/{name}")
    async def asset(name: str) -> Response:
        found = pages.asset(name)
        if found is None:
            raise HTTPException(404)
        return Response(found[0], media_type=found[1], headers=pages.HEADERS)

    @app.post("/control/open")
    async def open_page(request: Request) -> dict[str, bool]:
        if opener is None:
            raise HTTPException(503, "this server opens no browser")
        try:
            body = await _body(request)
            connected = voice is not None and voice.connected
            opened = opener.open(_text(body, "page"), connected=connected, force=body.get("force") is True)
        except ValueError as error:
            raise HTTPException(400, str(error)) from None
        return {"opened": opened}

    @app.get("/control/conversation")
    async def conversation() -> dict[str, Any]:
        return {"connected": voice is not None and voice.connected, "lines": voice.conversation() if voice else []}

    @app.get("/control/problems")
    async def current_problems() -> dict[str, list[str]]:
        return {"problems": await problems()}

    @app.get("/control/settings")
    async def read_settings() -> dict[str, Any]:
        return pages.shown(settings_module.load())

    @app.post("/control/settings")
    async def write_settings(request: Request) -> dict[str, Any]:
        try:
            chosen = pages.apply(await _body(request))
        except ValueError as error:
            raise HTTPException(400, str(error)) from None
        settings_module.save(chosen)
        return pages.shown(chosen)


def _public(path: str) -> bool:
    """The routes a browser loads with no token: the health check, the two pages, and their scripts."""
    return path in ("/health", "/voice", "/settings", "/favicon.ico") or path.startswith("/assets/")


def _lifespan(voice: Voice | None) -> Callable[[FastAPI], AbstractAsyncContextManager[None]]:
    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        if voice is None:
            yield
            return
        narrator = asyncio.get_running_loop().create_task(voice.narrate())
        try:
            yield
        finally:
            narrator.cancel()
            await voice.close()

    return lifespan


def _session_id(request: Request) -> str:
    session_id = request.headers.get(SESSION_HEADER, "").strip()
    if not session_id:
        raise HTTPException(400, f"{SESSION_HEADER}: expected an OpenCode session id")
    return session_id


async def _body(request: Request) -> dict[str, Any]:
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(400, "expected a JSON object") from None
    if not isinstance(body, dict):
        raise HTTPException(400, "expected a JSON object")
    return body


def _text(body: dict[str, Any], field: str) -> str:
    value = body.get(field)
    if not isinstance(value, str):
        raise HTTPException(400, f"{field}: expected a string")
    return value
