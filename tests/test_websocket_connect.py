"""Test the cloud client's websocket connection loop against a local server."""

from __future__ import annotations

import asyncio
from collections.abc import Generator
from typing import Any
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest
from aiohttp import (
    ClientSession,
    ClientTimeout,
    ClientWebSocketResponse,
    WSMessage,
    WSMsgType,
    web,
)
from aiointercept import CallbackResult, aiointercept
from yarl import URL

from pylamarzocco.clients import LaMarzoccoCloudClient
from pylamarzocco.const import StompMessageType
from pylamarzocco.models import ThingDashboardWebsocketConfig
from pylamarzocco.util import decode_stomp_ws_message, encode_stomp_ws_message

from .conftest import (
    HANDSHAKE_KEY,
    MOCK_SECRET_DATA,
    WEBSOCKET_URL,
    StompFrame,
    accept_stomp_connection,
    add_websocket_endpoint,
    dashboard_message,
    load_fixture,
    receive_frame,
)

pytestmark = pytest.mark.usefixtures("mock_access_token")


@pytest.fixture(name="reconnect_delay", autouse=True)
def fixture_reconnect_delay() -> Generator[AsyncMock]:
    """Skip the delays between connections."""
    with patch("pylamarzocco.clients._cloud.asyncio.sleep", AsyncMock()) as sleep:
        yield sleep


async def close_connection(ws: web.WebSocketResponse) -> None:
    """Accept a connection, and close it right away."""
    await accept_stomp_connection(ws, [])
    await ws.close()


@pytest.mark.parametrize(
    "response",
    [
        {"status": 401},
        # aiohttp retries a dropped GET once, so drop every attempt.
        {"exception": True, "repeat": True},
    ],
    ids=["rejected", "dropped"],
)
async def test_websocket_handshake_failure_stops_reconnecting(
    mock_aiointercept: aiointercept,
    client: LaMarzoccoCloudClient,
    serial: str,
    response: dict[str, Any],
) -> None:
    """A failed websocket handshake ends the connection loop."""
    mock_aiointercept.get(WEBSOCKET_URL, **response)
    connect_callback = MagicMock()
    disconnect_callback = MagicMock()

    async with asyncio.timeout(5):
        await client.websocket_connect(
            serial,
            connect_callback=connect_callback,
            disconnect_callback=disconnect_callback,
        )

    connect_callback.assert_not_called()
    disconnect_callback.assert_called_once()


async def test_websocket_handshake_timeout_reconnects(
    mock_aiointercept: aiointercept, serial: str
) -> None:
    """A websocket handshake timeout triggers a reconnect."""
    release = asyncio.Event()

    async def stall_handshake(url: URL, **kwargs: Any) -> CallbackResult:
        await release.wait()
        return CallbackResult(status=504)

    mock_aiointercept.get(WEBSOCKET_URL, callback=stall_handshake)
    mock_aiointercept.get(WEBSOCKET_URL, status=401)
    disconnect_callback = MagicMock()

    async with ClientSession(timeout=ClientTimeout(total=0.2)) as session:
        client = LaMarzoccoCloudClient("test", "test", MOCK_SECRET_DATA, session)
        try:
            async with asyncio.timeout(5):
                await client.websocket_connect(
                    serial, disconnect_callback=disconnect_callback
                )
        finally:
            release.set()

    assert len(mock_aiointercept.requests[HANDSHAKE_KEY]) == 2
    assert disconnect_callback.call_count == 2


async def test_websocket_session_survives_errors_and_reconnects(
    mock_aiointercept: aiointercept, client: LaMarzoccoCloudClient, serial: str
) -> None:
    """In-session errors are not fatal and a server close triggers a reconnect.

    STOMP errors, frames other than MESSAGE, unparsable frames and failing
    notification callbacks are skipped without ending the session.
    """
    frames: list[StompFrame] = []
    update = load_fixture("machine", "config_micra.json")
    update_message = dashboard_message(serial, update)

    async def session(ws: web.WebSocketResponse) -> None:
        await accept_stomp_connection(ws, frames)
        await ws.send_str(
            encode_stomp_ws_message(StompMessageType.ERROR, {"message": "Hiccup"})
        )
        await ws.send_str(
            encode_stomp_ws_message(StompMessageType.CONNECTED, {"version": "1.2"})
        )
        await ws.send_str("not a STOMP frame")
        await ws.send_str(update_message)
        await ws.send_str(update_message)
        await ws.close()

    add_websocket_endpoint(mock_aiointercept, session)
    mock_aiointercept.get(WEBSOCKET_URL, status=401)
    notification_callback = MagicMock(
        side_effect=[RuntimeError("callback failed"), None]
    )
    connect_callback = MagicMock()
    disconnect_callback = MagicMock()

    async with asyncio.timeout(5):
        await client.websocket_connect(
            serial,
            notification_callback=notification_callback,
            connect_callback=connect_callback,
            disconnect_callback=disconnect_callback,
        )

    assert [frame[0] for frame in frames] == [
        StompMessageType.CONNECT,
        StompMessageType.SUBSCRIBE,
    ]
    assert frames[1][1]["destination"] == f"/ws/sn/{serial}/dashboard"
    assert notification_callback.call_count == 2
    notification_callback.assert_called_with(
        ThingDashboardWebsocketConfig.from_dict(update)
    )
    connect_callback.assert_called_once()
    assert len(mock_aiointercept.requests[HANDSHAKE_KEY]) == 2
    assert disconnect_callback.call_count == 2
    assert client.websocket.connected is False


async def test_websocket_protocol_error_reconnects(
    mock_aiointercept: aiointercept,
    client: LaMarzoccoCloudClient,
    serial: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A websocket protocol error is logged with its cause and triggers a reconnect.

    Disconnecting afterwards is a no-op because the socket is already closed.
    """

    async def session(ws: web.WebSocketResponse) -> None:
        await accept_stomp_connection(ws, [])
        await ws.send_frame(b"\xff", WSMsgType.TEXT)
        async for _ in ws:
            pass

    add_websocket_endpoint(mock_aiointercept, session)
    mock_aiointercept.get(WEBSOCKET_URL, status=401)
    connect_callback = MagicMock()
    disconnect_callback = MagicMock()

    async with asyncio.timeout(5):
        await client.websocket_connect(
            serial,
            connect_callback=connect_callback,
            disconnect_callback=disconnect_callback,
        )
        await client.websocket.disconnect()

    assert "Invalid UTF-8 text message" in caplog.text
    connect_callback.assert_called_once()
    assert len(mock_aiointercept.requests[HANDSHAKE_KEY]) == 2
    assert disconnect_callback.call_count == 2
    assert client.websocket.connected is False


@pytest.mark.parametrize("close_type", [WSMsgType.CLOSING, WSMsgType.CLOSED])
async def test_websocket_close_message_reconnects(
    mock_aiointercept: aiointercept, serial: str, close_type: WSMsgType
) -> None:
    """A CLOSING or CLOSED message ends the session and triggers a reconnect.

    aiohttp's iterator ends on close messages before the client sees them, so
    use a websocket class that hands the server's close to the client as
    ``close_type`` and records whether the client keeps reading afterwards.
    """
    reads_after_close = 0

    class CloseSurfacingWebSocket(ClientWebSocketResponse):
        """Websocket response that surfaces the close message to its iterator."""

        async def __anext__(self) -> WSMessage:
            nonlocal reads_after_close
            if self.closed:
                reads_after_close += 1
                raise StopAsyncIteration
            msg = await self.receive()
            if msg.type is WSMsgType.CLOSE:
                return WSMessage(close_type, None, None)
            return msg

    async def session(ws: web.WebSocketResponse) -> None:
        await accept_stomp_connection(ws, [])
        await ws.close()

    add_websocket_endpoint(mock_aiointercept, session)
    mock_aiointercept.get(WEBSOCKET_URL, status=401)

    async with ClientSession(ws_response_class=CloseSurfacingWebSocket) as http:
        client = LaMarzoccoCloudClient("test", "test", MOCK_SECRET_DATA, http)
        async with asyncio.timeout(5):
            await client.websocket_connect(serial)

    assert reads_after_close == 0
    assert len(mock_aiointercept.requests[HANDSHAKE_KEY]) == 2
    assert client.websocket.connected is False


async def test_websocket_without_connected_frame_stops(
    mock_aiointercept: aiointercept, client: LaMarzoccoCloudClient, serial: str
) -> None:
    """A CONNECT that is not answered with CONNECTED ends the connection loop."""
    frames: list[StompFrame] = []

    async def session(ws: web.WebSocketResponse) -> None:
        frames.append(await receive_frame(ws))
        await ws.send_str(
            encode_stomp_ws_message(StompMessageType.ERROR, {"message": "Denied"})
        )
        async for msg in ws:
            frames.append(decode_stomp_ws_message(msg.data))

    add_websocket_endpoint(mock_aiointercept, session)
    connect_callback = MagicMock()
    disconnect_callback = MagicMock()

    async with asyncio.timeout(5):
        await client.websocket_connect(
            serial,
            connect_callback=connect_callback,
            disconnect_callback=disconnect_callback,
        )

    assert [frame[0] for frame in frames] == [StompMessageType.CONNECT]
    assert len(mock_aiointercept.requests[HANDSHAKE_KEY]) == 1
    connect_callback.assert_not_called()
    disconnect_callback.assert_called_once()


async def test_websocket_callback_error_stops(
    mock_aiointercept: aiointercept, client: LaMarzoccoCloudClient, serial: str
) -> None:
    """An error raised by a callback ends the connection loop without propagating."""

    async def session(ws: web.WebSocketResponse) -> None:
        await accept_stomp_connection(ws, [])
        async for _ in ws:
            pass

    add_websocket_endpoint(mock_aiointercept, session)
    connect_callback = MagicMock(side_effect=RuntimeError("callback failed"))
    disconnect_callback = MagicMock()

    async with asyncio.timeout(5):
        await client.websocket_connect(
            serial,
            connect_callback=connect_callback,
            disconnect_callback=disconnect_callback,
        )

    connect_callback.assert_called_once()
    assert len(mock_aiointercept.requests[HANDSHAKE_KEY]) == 1
    disconnect_callback.assert_called_once()


async def test_websocket_cancellation_unsubscribes(
    mock_aiointercept: aiointercept, client: LaMarzoccoCloudClient, serial: str
) -> None:
    """Cancelling the connection task unsubscribes and closes the websocket."""
    frames: list[StompFrame] = []
    connected = asyncio.Event()

    async def session(ws: web.WebSocketResponse) -> None:
        await accept_stomp_connection(ws, frames)
        async for msg in ws:
            frames.append(decode_stomp_ws_message(msg.data))

    session_finished = add_websocket_endpoint(mock_aiointercept, session)
    disconnect_callback = MagicMock()
    task = asyncio.create_task(
        client.websocket_connect(
            serial,
            connect_callback=connected.set,
            disconnect_callback=disconnect_callback,
        )
    )

    async with asyncio.timeout(5):
        await connected.wait()
        task.cancel()
        await task
        # A cancelled client closes without awaiting the server's close reply.
        await session_finished.wait()

    assert [frame[0] for frame in frames] == [
        StompMessageType.CONNECT,
        StompMessageType.SUBSCRIBE,
        StompMessageType.UNSUBSCRIBE,
    ]
    assert frames[2][1] == {"id": frames[1][1]["id"]}
    assert client.websocket.connected is False
    disconnect_callback.assert_called_once()


@pytest.mark.parametrize(
    ("constant", "value", "delays"),
    [
        pytest.param("RECONNECT_MAX_DELAY", 60, [1, 2, 4, 8], id="grows"),
        pytest.param("RECONNECT_MAX_DELAY", 3, [1, 2, 3, 3], id="limited"),
        pytest.param("RECONNECT_RESET_TIME", 0, [1, 1, 1, 1], id="starts_over"),
    ],
)
async def test_websocket_reconnect_delay(
    mock_aiointercept: aiointercept,
    client: LaMarzoccoCloudClient,
    serial: str,
    reconnect_delay: AsyncMock,
    constant: str,
    value: int,
    delays: list[int],
) -> None:
    """A server that keeps closing the connection isn't flooded with new ones."""
    for _ in delays:
        add_websocket_endpoint(mock_aiointercept, close_connection)
    mock_aiointercept.get(WEBSOCKET_URL, status=401)

    with patch(f"pylamarzocco.clients._cloud.{constant}", value):
        async with asyncio.timeout(5):
            await client.websocket_connect(serial)

    assert reconnect_delay.await_args_list == [call(delay) for delay in delays]


async def test_websocket_without_auto_reconnect(
    mock_aiointercept: aiointercept, client: LaMarzoccoCloudClient, serial: str
) -> None:
    """Without auto_reconnect, the connection is only made once."""
    add_websocket_endpoint(mock_aiointercept, close_connection)
    connect_callback = MagicMock()

    async with asyncio.timeout(5):
        await client.websocket_connect(
            serial, connect_callback=connect_callback, auto_reconnect=False
        )

    connect_callback.assert_called_once()
    assert len(mock_aiointercept.requests[HANDSHAKE_KEY]) == 1


async def test_websocket_cancelled_while_waiting(
    mock_aiointercept: aiointercept,
    client: LaMarzoccoCloudClient,
    serial: str,
    reconnect_delay: AsyncMock,
) -> None:
    """Cancelling also works between two connections."""
    add_websocket_endpoint(mock_aiointercept, close_connection)
    # only once, the test server sleeps as well
    reconnect_delay.side_effect = [asyncio.CancelledError, *[None] * 100]

    async with asyncio.timeout(5):
        await client.websocket_connect(serial)

    assert len(mock_aiointercept.requests[HANDSHAKE_KEY]) == 1


async def test_websocket_second_call_replaces_waiting_one(
    mock_aiointercept: aiointercept,
    client: LaMarzoccoCloudClient,
    serial: str,
    reconnect_delay: AsyncMock,
) -> None:
    """Only one connection is made if it is called again while waiting.

    Home Assistant does that every minute as long as the websocket isn't connected.
    """
    waiting, wake_up = asyncio.Event(), asyncio.Event()

    async def wait(_: float) -> None:
        waiting.set()
        await wake_up.wait()

    reconnect_delay.side_effect = wait
    add_websocket_endpoint(mock_aiointercept, close_connection)
    mock_aiointercept.get(WEBSOCKET_URL, status=401)

    async with asyncio.timeout(5):
        first_call = asyncio.create_task(client.websocket_connect(serial))
        await waiting.wait()
        await client.websocket_connect(serial, auto_reconnect=False)
        wake_up.set()
        await first_call

    assert len(mock_aiointercept.requests[HANDSHAKE_KEY]) == 2
