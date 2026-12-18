import asyncio
import gc
import json
import os
import sys
from unittest.mock import MagicMock, patch

import pytest
from jupyter_client.jsonutil import json_clean, json_default
from jupyter_client.session import Session
from jupyter_core.utils import ensure_async
from tornado import web
from zmq.eventloop.zmqstream import ZMQStream

from jupyter_server.serverapp import ServerApp
from jupyter_server.services.kernels.connection.channels import (
    LEAKED_STREAM_WARNING,
    ZMQChannelsWebsocketConnection,
)
from jupyter_server.services.kernels.websocket import KernelWebsocketHandler
from tests.utils import http_request


async def test_websocket_connection(jp_serverapp: ServerApp) -> None:
    app = jp_serverapp
    kernel_id = await app.kernel_manager.start_kernel()  # type:ignore[has-type]
    kernel = app.kernel_manager.get_kernel(kernel_id)
    request = http_request("foo", "GET")
    request.connection = MagicMock()
    handler = KernelWebsocketHandler(app.web_app, request)
    handler.ws_connection = MagicMock()
    handler.ws_connection.is_closing = lambda: False
    conn = ZMQChannelsWebsocketConnection(parent=kernel, websocket_handler=handler)
    handler.connection = conn
    await conn.prepare()
    await conn.connect()
    await asyncio.wrap_future(conn.nudge())
    session: Session = kernel.session
    msg = session.msg("data_pub", content={"a": "b"})
    data = json.dumps(
        json_clean(msg),
        default=json_default,
        ensure_ascii=False,
        allow_nan=False,
    )
    conn.handle_incoming_message(data)
    conn.handle_outgoing_message("iopub", session.serialize(msg))
    assert (
        conn.websocket_handler.select_subprotocol(["v1.kernel.websocket.jupyter.org"])
        == "v1.kernel.websocket.jupyter.org"
    )
    conn.write_stderr("test", {})
    conn.on_kernel_restarted()
    conn.on_restart_failed()
    conn._on_error("shell", msg, session.serialize(msg))


def _make_connection(app, kernel, session_id=None, timeout=0.01):
    """Build a ZMQChannelsWebsocketConnection with a mocked handler."""
    request = http_request("foo", "GET")
    request.connection = MagicMock()
    handler = KernelWebsocketHandler(app.web_app, request)
    handler.ws_connection = MagicMock()
    handler.ws_connection.is_closing = lambda: False
    conn = ZMQChannelsWebsocketConnection(parent=kernel, websocket_handler=handler)
    handler.connection = conn
    if session_id:
        conn.session.session = session_id
    conn.kernel_info_timeout = timeout
    return conn


@pytest.mark.filterwarnings("ignore::pytest.PytestUnraisableExceptionWarning")
async def test_nudge_cleanup_closes_transient_channels_when_iopub_closed(
    jp_serverapp: ServerApp,
) -> None:
    """If iopub is closed before nudge's cleanup callback fires (websocket
    teardown race), cleanup must still close the transient shell/control
    sockets it owns. Previously iopub.stop_on_recv() raised OSError inside
    the done-callback and aborted cleanup, leaving shell+control open."""
    app = jp_serverapp
    km = app.kernel_manager
    kernel_id = await km.start_kernel()
    kernel = km.get_kernel(kernel_id)
    await asyncio.sleep(1)

    conn = _make_connection(app, kernel)
    await conn.prepare()
    conn.create_stream()
    conn.kernel_info_timeout = 0.1

    # Track transient ZMQStreams created by nudge() from this point forward.
    created: list = []
    orig_init = ZMQStream.__init__

    def tracking_init(self, *args, **kwargs):
        orig_init(self, *args, **kwargs)
        created.append(self)

    ZMQStream.__init__ = tracking_init  # type: ignore[method-assign]
    try:
        # nudge() synchronously registers on_recv callbacks on iopub, then
        # returns. Close iopub immediately after so that when the cleanup
        # done-callback eventually fires, iopub is already closed and
        # iopub.stop_on_recv() hits the OSError path.
        f = conn.nudge()
        conn.channels["iopub"].close()
        try:
            await asyncio.wait_for(asyncio.wrap_future(f), timeout=2.0)
        except Exception:
            pass
        await asyncio.sleep(0.2)
    finally:
        ZMQStream.__init__ = orig_init  # type: ignore[method-assign]

    still_open = [s for s in created if not s.closed()]
    assert not still_open, (
        f"nudge leaked {len(still_open)} transient ZMQStream(s) when iopub "
        f"was closed before cleanup fired"
    )


@pytest.mark.skipif(sys.platform != "linux", reason="Requires /proc/self/fd")
@pytest.mark.filterwarnings("ignore::pytest.PytestUnraisableExceptionWarning")
async def test_no_fd_leak_on_buffer_restore_with_port_change(jp_serverapp: ServerApp) -> None:
    """Verify that stale buffered channels are closed when ports change on reconnect."""
    app = jp_serverapp
    km = app.kernel_manager
    kernel_id = await km.start_kernel()
    kernel = km.get_kernel(kernel_id)
    await asyncio.sleep(1)

    session_id = "fixed-session-for-test"

    # Warm up
    conn = _make_connection(app, kernel, session_id=session_id)
    conn.create_stream()
    try:
        await conn.nudge()
    except Exception:
        pass
    for s in conn.channels.values():
        if not s.closed():
            s.close()
    gc.collect()
    await asyncio.sleep(1)

    baseline_fds = len(os.listdir(f"/proc/{os.getpid()}/fd"))

    for _ in range(100):
        conn1 = _make_connection(app, kernel, session_id=session_id)
        conn1.create_stream()
        try:
            await conn1.nudge()
        except Exception:
            pass
        km._kernel_connections.setdefault(kernel_id, 0)
        km._kernel_connections[kernel_id] = 0
        km.start_buffering(kernel_id, conn1.session_key, conn1.channels)

        conn2 = _make_connection(app, kernel, session_id=session_id)
        km._kernel_connections[kernel_id] = 1
        with patch.object(km, "ports_changed", return_value=True):
            connected = conn2.connect()
        if connected:
            try:
                await connected
            except Exception:
                pass
        for s in conn2.channels.values():
            if not s.closed():
                s.close()
        conn2.channels = {}

    gc.collect()
    await asyncio.sleep(2)
    gc.collect()
    final_fds = len(os.listdir(f"/proc/{os.getpid()}/fd"))
    assert final_fds - baseline_fds <= 5, (
        f"FD leak detected: {final_fds - baseline_fds} FDs leaked "
        f"after 100 buffer-restore-with-port-change cycles"
    )


@pytest.mark.skipif(sys.platform != "linux", reason="Requires /proc/self/fd")
@pytest.mark.filterwarnings("ignore::pytest.PytestUnraisableExceptionWarning")
async def test_no_fd_leak_on_disconnect_with_orphaned_kernel_info_channel(
    jp_serverapp: ServerApp,
) -> None:
    """When a kernel does not reply to kernel_info_request (e.g. rogue/hung),
    kernel_info_channel is left open after nudge. It must be closed on
    disconnect, including the single-tab last-connection path that triggers
    start_buffering."""
    app = jp_serverapp
    km = app.kernel_manager
    kernel_id = await km.start_kernel()
    kernel = km.get_kernel(kernel_id)
    await asyncio.sleep(1)

    # Warm up
    conn = _make_connection(app, kernel)
    conn.create_stream()
    conn.kernel_info_channel = km.connect_shell(kernel_id)
    ZMQChannelsWebsocketConnection._open_sockets.add(conn)
    km._kernel_connections[kernel_id] = 1
    conn._counted = True
    conn.disconnect()
    gc.collect()
    await asyncio.sleep(1)

    baseline_fds = len(os.listdir(f"/proc/{os.getpid()}/fd"))

    for _ in range(100):
        conn = _make_connection(app, kernel)
        conn.create_stream()
        # Simulate rogue kernel: kernel_info_channel opened but reply never arrives
        conn.kernel_info_channel = km.connect_shell(kernel_id)
        ZMQChannelsWebsocketConnection._open_sockets.add(conn)
        # Natural single-tab flow: last connection disconnects -> start_buffering
        km._kernel_connections[kernel_id] = 1
        conn._counted = True
        conn.disconnect()

    gc.collect()
    await asyncio.sleep(2)
    gc.collect()
    final_fds = len(os.listdir(f"/proc/{os.getpid()}/fd"))
    assert final_fds - baseline_fds <= 5, (
        f"FD leak detected: {final_fds - baseline_fds} FDs leaked after 100 "
        f"disconnects with orphaned kernel_info_channel"
    )


@pytest.mark.skipif(sys.platform == "win32", reason="Times out on Windows")
async def test_disconnect_resolves_orphaned_kernel_info_future(jp_serverapp: ServerApp) -> None:
    """Disconnecting with an orphaned kernel_info channel should not leave
    kernel_manager._kernel_info_future pending, which would block reconnects
    waiting for a never-arriving kernel_info reply."""
    app = jp_serverapp
    km = app.kernel_manager
    kernel_id = await km.start_kernel()
    kernel = km.get_kernel(kernel_id)

    conn1 = _make_connection(app, kernel, timeout=5.0)
    conn1.create_stream()
    conn1.session.key = kernel.session.key
    conn1.session_key = f"{kernel_id}:{conn1.session.session}"

    # Simulate an in-flight kernel_info request that never gets a reply.
    conn1.kernel_info_channel = km.connect_shell(kernel_id)
    km._kernel_info_future = conn1._kernel_info_future

    # Force the buffering early-return path in disconnect().
    # disconnect() first decrements the connection count via
    # notify_disconnect(), so start at 1 to reach the == 0 branch.
    km._kernel_connections[kernel_id] = 1
    conn1._counted = True
    ZMQChannelsWebsocketConnection._open_sockets.add(conn1)
    conn1.disconnect()

    # Regression check: pending shared future must be resolved by disconnect.
    assert conn1._kernel_info_future.done()

    # A new connection should not block waiting on the stale pending future.
    conn2 = _make_connection(app, kernel, timeout=0.2)
    conn2.create_stream()
    conn2.session.key = kernel.session.key
    conn2.kernel_info_timeout = 0.2
    await asyncio.wait_for(asyncio.wrap_future(conn2.request_kernel_info()), timeout=1.0)


@pytest.mark.parametrize("buffer_offline_messages", [True, False])
async def test_nudge_stops_when_disconnected_mid_nudge(
    jp_serverapp: ServerApp, buffer_offline_messages: bool
) -> None:
    """Closing the websocket right after connect() must not leave the
    transient shell/control streams of nudge() open until kernel_info_timeout."""
    app = jp_serverapp
    km = app.kernel_manager
    km.buffer_offline_messages = buffer_offline_messages
    kernel_id = await km.start_kernel()
    kernel = km.get_kernel(kernel_id)
    await asyncio.sleep(1)

    conn = _make_connection(app, kernel, timeout=30)
    conn.session_key = f"{kernel_id}:{conn.session.session}"
    created: list = []
    orig_init = ZMQStream.__init__

    def tracking_init(self, *args, **kwargs):
        orig_init(self, *args, **kwargs)
        created.append(self)

    with patch.object(ZMQStream, "__init__", tracking_init):
        conn.connect()
        conn.disconnect()
        await asyncio.sleep(1)

    transient = [s for s in created if getattr(s, "channel", None) is None]
    assert len(transient) == 2
    assert all(s.closed() for s in transient)
    km.stop_buffering(kernel_id)


async def test_nudge_closes_shell_when_connect_control_fails(jp_serverapp: ServerApp) -> None:
    app = jp_serverapp
    km = app.kernel_manager
    kernel_id = await km.start_kernel()
    kernel = km.get_kernel(kernel_id)
    conn = _make_connection(app, kernel)
    conn.create_stream()
    shell = km.connect_shell(kernel_id)
    with (
        patch.object(kernel, "connect_shell", return_value=shell),
        patch.object(kernel, "connect_control", side_effect=OSError("boom")),
        pytest.raises(OSError),
    ):
        conn.nudge()
    assert shell.closed()
    for s in conn.channels.values():
        s.close()


async def test_create_stream_failure_leaves_no_streams(jp_serverapp: ServerApp) -> None:
    """A failure part-way through create_stream() must close what was created,
    and the following disconnect() must not raise."""
    app = jp_serverapp
    km = app.kernel_manager
    kernel_id = await km.start_kernel()
    kernel = km.get_kernel(kernel_id)
    conn = _make_connection(app, kernel)
    conn.session_key = f"{kernel_id}:{conn.session.session}"
    created: list = []
    orig_init = ZMQStream.__init__

    def tracking_init(self, *args, **kwargs):
        orig_init(self, *args, **kwargs)
        created.append(self)

    with (
        patch.object(ZMQStream, "__init__", tracking_init),
        patch.object(kernel, "connect_stdin", side_effect=OSError("boom")),
    ):
        with pytest.raises(OSError):
            conn.connect()
        assert len(created) == 3
        assert all(s.closed() for s in created)
        assert conn.channels == {}
        conn.disconnect()  # used to raise KeyError
    assert km._kernel_connections[kernel_id] == 0
    assert kernel_id not in km._kernel_buffers


async def test_connect_http_error_leaves_nothing_to_buffer(jp_serverapp: ServerApp) -> None:
    """connect() failing with an HTTPError closes its streams; they must not be
    buffered, or stop_buffering() later trips over the closed streams."""
    app = jp_serverapp
    km = app.kernel_manager
    kernel_id = await km.start_kernel()
    kernel = km.get_kernel(kernel_id)
    conn = _make_connection(app, kernel)
    conn.session_key = f"{kernel_id}:{conn.session.session}"
    with patch.object(conn, "nudge", side_effect=web.HTTPError(500)):
        assert conn.connect() is None
    assert all(s.closed() for s in conn.channels.values())
    assert kernel_id not in km._kernel_buffers
    km.stop_buffering(kernel_id)


async def test_stop_buffering_tolerates_closed_streams(jp_serverapp: ServerApp) -> None:
    km = jp_serverapp.kernel_manager
    kernel_id = await km.start_kernel()
    stream = km.connect_iopub(kernel_id)
    km.start_buffering(kernel_id, "key", {"iopub": stream})
    stream.close()  # closed behind the buffer's back
    km.stop_buffering(kernel_id)  # used to raise AttributeError


async def test_kernel_died_closes_activity_stream(jp_serverapp: ServerApp) -> None:
    km = jp_serverapp.kernel_manager
    kernel_id = await km.start_kernel()
    kernel = km.get_kernel(kernel_id)
    while getattr(kernel, "_activity_stream", None) is None:  # watching starts asynchronously
        await asyncio.sleep(0.05)
    stream = kernel._activity_stream
    assert stream is not None and not stream.closed()
    await ensure_async(kernel.shutdown_kernel(now=True))  # the kernel really is dead
    km._handle_kernel_died(kernel_id)
    assert stream.closed()
    # a second call (kernel already gone) must be harmless
    km._handle_kernel_died(kernel_id)


async def test_disconnect_without_connect_keeps_connection_count(jp_serverapp: ServerApp) -> None:
    """The client can go away while the handler is still in prepare(); the
    resulting disconnect() must not decrement a count it never incremented."""
    app = jp_serverapp
    km = app.kernel_manager
    kernel_id = await km.start_kernel()
    kernel = km.get_kernel(kernel_id)
    conn = _make_connection(app, kernel)
    conn.session_key = f"{kernel_id}:{conn.session.session}"
    km._kernel_connections[kernel_id] = 1  # another, live connection
    conn.disconnect()
    assert km._kernel_connections[kernel_id] == 1
    conn.disconnect()
    assert km._kernel_connections[kernel_id] == 1


async def test_bad_kernel_info_reply_closes_channel(jp_serverapp: ServerApp) -> None:
    app = jp_serverapp
    km = app.kernel_manager
    kernel_id = await km.start_kernel()
    conn = _make_connection(app, km.get_kernel(kernel_id))
    channel = conn.kernel_info_channel = km.connect_shell(kernel_id)
    conn._handle_kernel_info_reply([b"<IDS|MSG>", b"badsig", b"a", b"b", b"c", b"d"])
    assert conn._kernel_info_future.done()
    assert channel.closed()
    assert conn.kernel_info_channel is None


@pytest.mark.expect_stream_leak
async def test_leaked_stream_is_reported_and_closed(
    jp_serverapp: ServerApp, caplog: pytest.LogCaptureFixture
) -> None:
    """A stream the connection owns but nobody closed is warned about, then closed."""
    app = jp_serverapp
    km = app.kernel_manager
    kernel_id = await km.start_kernel()
    conn = _make_connection(app, km.get_kernel(kernel_id))
    conn.create_stream()
    leaked = conn._own_stream("forgotten", km.connect_shell(kernel_id))
    conn.disconnect()
    assert leaked.closed()
    messages = [r.getMessage() for r in caplog.records if LEAKED_STREAM_WARNING in r.getMessage()]
    assert len(messages) == 1
    assert "forgotten" in messages[0] and kernel_id in messages[0]
