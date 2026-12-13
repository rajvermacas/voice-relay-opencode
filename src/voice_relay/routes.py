"""The HTTP routes of the mod and the tray, and the guard that keeps websites out."""

from __future__ import annotations

import asyncio
import hmac
import time
from typing import Any

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse, PlainTextResponse
from loguru import logger
from starlette.types import ASGIApp, Receive, Scope, Send

from . import desktop, settings
from .bridge import Bridge
from .context import used as context_used
from .history import History
from .processors import Microphone
from .sessions import AGENTS, CLAUDE, Session

SESSION_HEADER = "x-claude-session"
PAGES = {"client": "/voice", "settings": "/settings"}
REOPEN_SECONDS = 60.0


class LocalOnly:
    """Refuses a request whose Host or Origin is not this server: a website in the browser
    cannot reach the voice bot or a route, and DNS rebinding fails."""

    def __init__(self, app: ASGIApp, port: int) -> None:
        self.app = app
        self.hosts = {f"{settings.HOST}:{port}".encode(), f"localhost:{port}".encode()}
        self.origins = {b"http://" + host for host in self.hosts}

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] in ("http", "websocket"):
            headers = dict(scope["headers"])
            origin = headers.get(b"origin")
            if headers.get(b"host") not in self.hosts or origin not in (None, *self.origins):
                if scope["type"] == "websocket":
                    await send({"type": "websocket.close", "code": 1008})
                else:
                    await PlainTextResponse("expected a request from this computer", 403)(
                        scope, receive, send
                    )
                return
        await self.app(scope, receive, send)


def mount(
    app: FastAPI,
    *,
    bridge: Bridge,
    microphone: Microphone,
    history: History,
    token: str,
    port: int,
    poll: float,
) -> None:
    """Adds the guard, the mod routes under /claude and the tray routes under /desktop."""
    app.add_middleware(LocalOnly, port=port)
    shown = [-REOPEN_SECONDS]  # when the voice window last opened for a mod

    def authorize(request: Request) -> None:
        given = request.headers.get("authorization", "")
        if not hmac.compare_digest(given.encode(), f"Bearer {token}".encode()):
            raise HTTPException(401, "authorization: expected 'Bearer <the token file>'")

    def linked(request: Request) -> Session:
        authorize(request)
        session_id = _session_id(request)
        if bridge.sessions.closed(session_id):
            raise HTTPException(410, f"{SESSION_HEADER}: this session was closed by voice")
        if session_id not in bridge.sessions:
            raise HTTPException(409, f"{SESSION_HEADER}: expected a linked session")
        return bridge.sessions[session_id]

    @app.get("/claude/health")
    async def health() -> Response:
        return JSONResponse({"service": "voice-relay", "problems": settings.problems()})

    @app.post("/claude/link")
    async def link(request: Request) -> Response:
        authorize(request)
        body = await _body(request)
        agent = AGENTS.get(_text(body, "agent", "claude"), CLAUDE)
        session_id = _session_id(request)
        closing = session_id in bridge.sessions and bridge.sessions[session_id].closing
        if body.get("restore") is True and (closing or bridge.sessions.closed(session_id)):
            # a client relinking on its own (a 409, a reload) must not undo a close by voice,
            # even one whose unlink never arrived
            raise HTTPException(410, f"{SESSION_HEADER}: this session was closed by voice")
        name = await bridge.link(
            _session_id(request), _text(body, "name"), _text(body, "cwd", ""), agent
        )
        return JSONResponse({"name": name})

    @app.post("/claude/claim")
    async def claim(request: Request) -> Response:
        """An OpenCode session asks whether the voice opened it; if so, it is linked now."""
        authorize(request)
        body = await _body(request)
        cwd = _text(body, "cwd", "")
        name = await bridge.claim(_session_id(request), cwd, _text(body, "name"))
        return JSONResponse({"claimed": name is not None, "name": name})

    @app.post("/claude/unlink")
    async def unlink(request: Request) -> Response:
        authorize(request)
        await bridge.unlink(_session_id(request))
        return Response(status_code=204)

    @app.get("/claude/next")
    async def next_command(request: Request) -> Response:
        command = await linked(request).next(poll)
        return Response(status_code=204) if command is None else JSONResponse(command)

    @app.post("/claude/progress")
    async def progress(request: Request) -> Response:
        bridge.progress(linked(request), _text(await _body(request), "line"))
        return Response(status_code=204)

    @app.post("/claude/context")
    async def context(request: Request) -> Response:
        session, body = linked(request), await _body(request)
        return _delivered(await bridge.history(session, _text(body, "history")), "history")

    @app.post("/claude/typed")
    async def typed(request: Request) -> Response:
        session, body = linked(request), await _body(request)
        return _delivered(await bridge.typed(session, _text(body, "text")), "typed prompt")

    @app.post("/claude/waiting")
    async def waiting(request: Request) -> Response:
        session, body = linked(request), await _body(request)
        return _delivered(await bridge.waiting(session, _text(body, "action")), "approval")

    @app.post("/claude/answer")
    async def answer(request: Request) -> Response:
        session, body = linked(request), await _body(request)
        peer = f"{request.client.host}:{request.client.port}" if request.client else ""
        answer_id = _text(body, "id", "")  # OpenCode's message or event id; Claude Code sends none
        delivered = await bridge.answer(
            session, _text(body, "answer"), peer=peer, answer_id=answer_id
        )
        return _delivered(delivered, "answer")

    @app.get("/desktop/state")
    async def state(request: Request) -> Response:
        authorize(request)
        sessions = bridge.sessions.all()
        found = await asyncio.gather(
            *(asyncio.to_thread(context_used, session) for session in sessions)
        )
        use = {
            session.session_id: figure
            for session, figure in zip(sessions, found, strict=True)
            if figure is not None
        }
        return JSONResponse(
            {
                "voice": bridge.voice(),
                "muted": microphone.muted,
                "sound": microphone.sound,
                "sessions": bridge.state(use),
                "context": bridge.context.state(),
                "problems": len(settings.problems()),
                "config": settings.version(),
                "conversation": history.current,
                "said": history.said,
            }
        )

    @app.post("/desktop/open")
    async def open_page(request: Request) -> Response:
        authorize(request)
        page = _text(await _body(request), "page")
        if page not in PAGES:
            raise HTTPException(400, "page: expected client or settings")
        if page == "client":
            # a second session links before anyone presses Connect: one window is enough
            recent = (
                SESSION_HEADER in request.headers and time.monotonic() - shown[0] < REOPEN_SECONDS
            )
            if bridge.voice() or recent:
                return Response(status_code=204)
            shown[0] = time.monotonic()
        desktop.show(f"http://{settings.HOST}:{port}{PAGES[page]}", window=page == "client")
        return Response(status_code=204)

    @app.get("/desktop/history")
    async def saved_history(request: Request, q: str = "") -> Response:
        """The saved conversations, newest first, for the voice window's sidebar."""
        authorize(request)
        return JSONResponse({"conversations": history.conversations(q)})

    @app.get("/desktop/history/{conversation}")
    async def saved_conversation(request: Request, conversation: float) -> Response:
        """One saved conversation, oldest line first."""
        authorize(request)
        return JSONResponse({"lines": history.lines(conversation)})

    @app.post("/desktop/new")
    async def new_conversation(request: Request) -> Response:
        """The New conversation button: a fresh thread, and the voice agent's memory with it once
        the window reconnects."""
        authorize(request)
        history.fresh()
        return Response(status_code=204)

    @app.post("/desktop/stop")
    async def stop_turn(request: Request) -> Response:
        """The Stop button on a session card in the voice window."""
        authorize(request)
        found = bridge.sessions.find(_text(await _body(request), "name"))
        if isinstance(found, str):
            raise HTTPException(409, found)
        bridge.abort(found)
        return Response(status_code=204)

    @app.post("/desktop/close")
    async def close_session(request: Request) -> Response:
        """The Close button on a session card in the voice window: stop its turn, then unlink it."""
        authorize(request)
        found = bridge.sessions.find(_text(await _body(request), "name"))
        if isinstance(found, str):
            raise HTTPException(409, found)
        await bridge.close(found)
        return Response(status_code=204)

    @app.post("/desktop/mute")
    async def mute(request: Request) -> Response:
        authorize(request)
        muted = (await _body(request)).get("muted")
        if not isinstance(muted, bool):
            raise HTTPException(400, "muted: expected true or false")
        microphone.muted = muted
        return Response(status_code=204)

    @app.post("/desktop/sound")
    async def sound(request: Request) -> Response:
        authorize(request)
        on = (await _body(request)).get("sound")
        if not isinstance(on, bool):
            raise HTTPException(400, "sound: expected true or false")
        microphone.sound = on
        return Response(status_code=204)

    @app.post("/desktop/quit")
    async def quit_server(request: Request) -> Response:
        authorize(request)
        asyncio.get_running_loop().call_later(0.2, desktop.stop)
        return Response(status_code=204)


def _delivered(delivered: bool, kind: str) -> Response:
    """204 when the voice client got it, 202 when none is connected. 409 means an unknown
    session alone, the mod's cue to link again."""
    if not delivered:
        logger.info("a session {} found no voice client", kind)
    return Response(status_code=204 if delivered else 202)


async def _body(request: Request) -> dict[str, Any]:
    try:
        body = await request.json() if await request.body() else {}
    except ValueError:
        raise HTTPException(400, "body: expected JSON") from None
    if not isinstance(body, dict):
        raise HTTPException(400, f"body: expected a JSON object, got {type(body).__name__}")
    return body


def _text(body: dict[str, Any], field: str, default: str | None = None) -> str:
    value = body.get(field, default)
    if not isinstance(value, str):
        raise HTTPException(400, f"{field}: expected a string, got {type(value).__name__}")
    return value


def _session_id(request: Request) -> str:
    session_id = request.headers.get(SESSION_HEADER, "")
    if not session_id:
        raise HTTPException(400, f"{SESSION_HEADER}: expected a Claude Code or OpenCode session id")
    return session_id
