import asyncio
import time

import httpx
import pytest

from voice_relay_opencode import bridge as bridge_module
from voice_relay_opencode.app import create_app
from voice_relay_opencode.bridge import Bridge

TOKEN = "test-token"
AUTH = {"authorization": f"Bearer {TOKEN}"}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def bridge() -> Bridge:
    return Bridge()


@pytest.fixture
async def client(bridge: Bridge):
    transport = httpx.ASGITransport(app=create_app(bridge, TOKEN, poll=0.2))
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as http:
        yield http


def as_session(session_id: str) -> dict[str, str]:
    return {**AUTH, "x-opencode-session": session_id}


async def link(client: httpx.AsyncClient, session_id: str, name: str) -> str:
    reply = await client.post("/session/link", headers=as_session(session_id), json={"name": name, "cwd": f"/p/{name}"})
    assert reply.status_code == 200
    return reply.json()["name"]


@pytest.mark.anyio
async def test_routes_need_the_token_and_a_local_host(client: httpx.AsyncClient) -> None:
    assert (await client.get("/health")).status_code == 200
    assert (await client.get("/control/state")).status_code == 401
    assert (await client.get("/control/state", headers={"authorization": "Bearer wrong"})).status_code == 401
    assert (await client.get("http://evil.example/control/state", headers=AUTH)).status_code == 403


@pytest.mark.anyio
async def test_link_gives_each_session_its_own_name_and_keeps_it_on_relink(client: httpx.AsyncClient) -> None:
    assert await link(client, "ses_a", "My API") == "my-api"
    assert await link(client, "ses_b", "my-api") == "my-api-2"
    assert await link(client, "ses_a", "renamed") == "my-api"


@pytest.mark.anyio
async def test_a_task_reaches_only_the_named_session(client: httpx.AsyncClient) -> None:
    await link(client, "ses_a", "api")
    await link(client, "ses_b", "web")
    reply = await client.post("/control/task", headers=AUTH, json={"session": "web", "text": "run the tests"})
    assert reply.json() == {"session": "web"}
    assert (await client.get("/session/next", headers=as_session("ses_a"))).status_code == 204
    command = await client.get("/session/next", headers=as_session("ses_b"))
    assert command.json() == {"kind": "task", "text": "run the tests"}


@pytest.mark.anyio
async def test_an_unknown_session_id_must_link_again_and_an_unknown_name_lists_the_linked_ones(
    client: httpx.AsyncClient,
) -> None:
    assert (await client.get("/session/next", headers=as_session("ses_gone"))).status_code == 409
    await link(client, "ses_a", "api")
    reply = await client.post("/control/task", headers=AUTH, json={"session": "docs", "text": "x"})
    assert reply.status_code == 404
    assert "api" in reply.json()["error"]


@pytest.mark.anyio
async def test_reports_set_the_session_state_and_reach_the_voice_agent(client: httpx.AsyncClient, bridge: Bridge) -> None:
    await link(client, "ses_a", "api")
    await client.post("/session/report", headers=as_session("ses_a"), json={"kind": "waiting", "text": "shell rm -rf build"})
    assert (await client.get("/control/state", headers=AUTH)).json()["sessions"][0] | {"cwd": ""} == {
        "name": "api", "cwd": "", "running": True, "waiting": "shell rm -rf build",
    }
    await client.post("/session/report", headers=as_session("ses_a"), json={"kind": "answer", "text": "Done."})
    state = (await client.get("/control/state", headers=AUTH)).json()["sessions"][0]
    assert (state["running"], state["waiting"]) == (False, None)
    events = [bridge.events.get_nowait() for _ in range(2)]
    assert [(e.kind, e.session, e.text) for e in events] == [("waiting", "api", "shell rm -rf build"), ("answer", "api", "Done.")]


@pytest.mark.anyio
async def test_a_bad_report_kind_is_refused(client: httpx.AsyncClient) -> None:
    await link(client, "ses_a", "api")
    reply = await client.post("/session/report", headers=as_session("ses_a"), json={"kind": "shout", "text": ""})
    assert reply.status_code == 400


@pytest.mark.anyio
async def test_history_is_asked_of_the_session_and_returned(client: httpx.AsyncClient) -> None:
    await link(client, "ses_a", "api")

    async def session_side() -> None:
        command = await client.get("/session/next", headers=as_session("ses_a"))
        assert command.json()["kind"] == "context"
        await client.post("/session/history", headers=as_session("ses_a"), json={"history": "Operator: hi"})

    asked = asyncio.create_task(client.post("/control/history", headers=AUTH, json={"session": "api"}))
    await session_side()
    assert (await asked).json() == {"history": "Operator: hi"}


@pytest.mark.anyio
async def test_abort_goes_to_the_session(client: httpx.AsyncClient) -> None:
    await link(client, "ses_a", "api")
    assert (await client.post("/control/abort", headers=AUTH, json={"session": "ap"})).json() == {"session": "api"}
    assert (await client.get("/session/next", headers=as_session("ses_a"))).json()["kind"] == "abort"


@pytest.mark.anyio
async def test_a_session_that_stops_polling_is_dropped(
    client: httpx.AsyncClient, bridge: Bridge, monkeypatch: pytest.MonkeyPatch
) -> None:
    await link(client, "ses_a", "api")
    later = time.monotonic() + bridge_module.STALE_SECONDS + 1
    monkeypatch.setattr(bridge_module.time, "monotonic", lambda: later)
    assert (await client.get("/control/state", headers=AUTH)).json() == {"sessions": []}
