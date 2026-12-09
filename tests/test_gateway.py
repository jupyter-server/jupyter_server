"""Test GatewayClient"""

import asyncio
import json
import logging
import os
import uuid
from datetime import datetime, timedelta, timezone
from io import BytesIO
from queue import Empty
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
import tornado
from jupyter_core.utils import ensure_async
from tornado.concurrent import Future
from tornado.httpclient import HTTPRequest, HTTPResponse
from tornado.httputil import HTTPHeaders
from tornado.queues import Queue
from tornado.web import HTTPError
from traitlets import Int, Unicode
from traitlets.config import Config

from jupyter_server.gateway.connections import GatewayWebSocketConnection
from jupyter_server.gateway.gateway_client import GatewayTokenRenewerBase, NoOpTokenRenewer
from jupyter_server.gateway.managers import (
    ChannelQueue,
    GatewayClient,
    GatewayKernelManager,
    GatewayManagedSessionManager,
    GatewaySessionManager,
)
from jupyter_server.services.kernels.websocket import KernelWebsocketHandler

from .utils import expected_http_error, http_request

pytest_plugins = ["jupyter_events.pytest_plugin"]


def generate_kernelspec(name):
    argv_stanza = ["python", "-m", "ipykernel_launcher", "-f", "{connection_file}"]
    spec_stanza = {
        "spec": {
            "argv": argv_stanza,
            "env": {},
            "display_name": name,
            "language": "python",
            "interrupt_mode": "signal",
            "metadata": {},
        }
    }
    kernelspec_stanza = {
        "name": name,
        "spec": spec_stanza,
        "resources": {
            "logo-64x64": f"f/kernelspecs/{name}/logo-64x64.png",
            "url": "https://example.com/example-url",
        },
    }
    return kernelspec_stanza


# We'll mock up two kernelspecs - kspec_foo and kspec_bar
kernelspecs: dict = {
    "default": "kspec_foo",
    "kernelspecs": {
        "kspec_foo": generate_kernelspec("kspec_foo"),
        "kspec_bar": generate_kernelspec("kspec_bar"),
    },
}


# maintain a dictionary of expected running kernels.  Key = kernel_id, Value = model.
running_kernels = {}

# Dictionary of kernels to transiently omit from list results.
#
# This is used to simulate inconsistency in list results from the Gateway server
# due to issues like race conditions, bugs, etc.
omitted_kernels: dict[str, bool] = {}


def generate_model(name):
    """Generate a mocked kernel model.  Caller is responsible for adding model to running_kernels dictionary."""
    dt = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    kernel_id = str(uuid.uuid4())
    model = {
        "id": kernel_id,
        "name": name,
        "last_activity": str(dt),
        "execution_state": "idle",
        "connections": 1,
    }
    return model


async def mock_gateway_request(url, **kwargs):
    method = "GET"
    if kwargs["method"]:
        method = kwargs["method"]

    request = HTTPRequest(url=url, **kwargs)

    endpoint = str(url)

    # Session requests (only issued by GatewayManagedSessionManager)
    if "/api/sessions" in endpoint:
        return await mock_gateway_session_request(request, endpoint, method, kwargs.get("body"))

    # Fetch all kernelspecs
    if endpoint.endswith("/api/kernelspecs") and method == "GET":
        response_buf = BytesIO(json.dumps(kernelspecs).encode("utf-8"))
        response = await ensure_async(HTTPResponse(request, 200, buffer=response_buf))
        return response

    # Fetch named kernelspec
    if endpoint.rfind("/api/kernelspecs/") >= 0 and method == "GET":
        requested_kernelspec = endpoint.rpartition("/")[2]
        kspecs: dict = kernelspecs["kernelspecs"]
        if requested_kernelspec in kspecs:
            response_str = json.dumps(kspecs.get(requested_kernelspec))
            response_buf = BytesIO(response_str.encode("utf-8"))
            response = await ensure_async(HTTPResponse(request, 200, buffer=response_buf))
            return response
        else:
            raise HTTPError(404, message="Kernelspec does not exist: %s" % requested_kernelspec)

    # Fetch kernelspec asset
    if endpoint.rfind("/kernelspecs/") >= 0 and method == "GET":
        response_buf = BytesIO(b"foo")
        response = await ensure_async(HTTPResponse(request, 200, buffer=response_buf))
        return response

    # Create kernel
    if endpoint.endswith("/api/kernels") and method == "POST":
        json_body = json.loads(kwargs["body"])
        name = json_body.get("name")
        env = json_body.get("env")
        kspec_name = env.get("KERNEL_KSPEC_NAME")
        assert name == kspec_name  # Ensure that KERNEL_ env values get propagated
        # Verify env propagation is well-behaved...
        assert "FOO" in env
        assert "BAR" in env
        assert "BAZ" not in env
        model = generate_model(name)
        running_kernels[model.get("id")] = model  # Register model as a running kernel
        response_buf = BytesIO(json.dumps(model).encode("utf-8"))
        response = await ensure_async(HTTPResponse(request, 201, buffer=response_buf))
        return response

    # Fetch list of running kernels
    if endpoint.endswith("/api/kernels") and method == "GET":
        kernels = []
        for kernel_id in running_kernels:
            if kernel_id in omitted_kernels:
                omitted_kernels.pop(kernel_id)
            else:
                model = running_kernels.get(kernel_id)
                kernels.append(model)
        response_buf = BytesIO(json.dumps(kernels).encode("utf-8"))
        response = await ensure_async(HTTPResponse(request, 200, buffer=response_buf))
        return response

    # Interrupt or restart existing kernel
    if endpoint.rfind("/api/kernels/") >= 0 and method == "POST":
        requested_kernel_id, sep, action = endpoint.rpartition("/api/kernels/")[2].rpartition("/")

        if action == "interrupt":
            if requested_kernel_id in running_kernels:
                response = await ensure_async(HTTPResponse(request, 204))
                return response
            else:
                raise HTTPError(404, message="Kernel does not exist: %s" % requested_kernel_id)
        elif action == "restart":
            if requested_kernel_id in running_kernels:
                response_str = json.dumps(running_kernels.get(requested_kernel_id))
                response_buf = BytesIO(response_str.encode("utf-8"))
                response = await ensure_async(HTTPResponse(request, 204, buffer=response_buf))
                return response
            else:
                raise HTTPError(404, message="Kernel does not exist: %s" % requested_kernel_id)
        else:
            raise HTTPError(404, message="Bad action detected: %s" % action)

    # Shutdown existing kernel
    if endpoint.rfind("/api/kernels/") >= 0 and method == "DELETE":
        requested_kernel_id = endpoint.rpartition("/")[2]
        if requested_kernel_id not in running_kernels:
            raise HTTPError(404, message="Kernel does not exist: %s" % requested_kernel_id)

        running_kernels.pop(
            requested_kernel_id
        )  # Simulate shutdown by removing kernel from running set
        response = await ensure_async(HTTPResponse(request, 204))
        return response

    # Fetch existing kernel
    if endpoint.rfind("/api/kernels/") >= 0 and method == "GET":
        requested_kernel_id = endpoint.rpartition("/")[2]
        if requested_kernel_id in running_kernels:
            response_str = json.dumps(running_kernels.get(requested_kernel_id))
            response_buf = BytesIO(response_str.encode("utf-8"))
            response = await ensure_async(HTTPResponse(request, 200, buffer=response_buf))
            return response
        else:
            raise HTTPError(404, message="Kernel does not exist: %s" % requested_kernel_id)


# Sessions stored by the mocked gateway.  Key = session_id, Value = row (dict).
running_sessions: dict[str, dict[str, Any]] = {}

# (method, url) of each session request received by the mocked gateway.
gateway_session_requests: list[tuple[str, str]] = []

# Whether the mocked gateway returns the legacy session model used by Kernel Gateway
# and Enterprise Gateway ({"id", "notebook": {"path"}, "kernel"}) or the jupyter_server model.
gateway_session_model: dict[str, bool] = {"legacy": True}


def gateway_session_response_model(row):
    """Build the session model returned by the mocked gateway for a stored row."""
    kernel = running_kernels.get(row["kernel_id"])
    if gateway_session_model["legacy"]:
        return {"id": row["session_id"], "notebook": {"path": row["path"]}, "kernel": kernel}
    return {
        "id": row["session_id"],
        "path": row["path"],
        "name": row["name"],
        "type": row["type"],
        "kernel": kernel,
    }


async def mock_gateway_session_request(request, endpoint, method, body):
    """Emulate the gateway's /api/sessions endpoints."""
    gateway_session_requests.append((method, endpoint))

    def respond(code, model=None):
        buffer = BytesIO(json.dumps(model).encode("utf-8")) if model is not None else None
        return HTTPResponse(request, code, buffer=buffer)

    session_id = endpoint.rpartition("/api/sessions")[2].strip("/")

    # Create session (and its kernel)
    if not session_id and method == "POST":
        json_body = json.loads(body)
        kernel_name = (json_body.get("kernel") or {}).get("name") or "kspec_foo"
        kernel = generate_model(kernel_name)
        running_kernels[kernel["id"]] = kernel
        row = {
            "session_id": str(uuid.uuid4()),
            "path": json_body.get("path"),
            "name": json_body.get("name"),
            "type": json_body.get("type"),
            "kernel_id": kernel["id"],
        }
        running_sessions[row["session_id"]] = row
        return respond(201, gateway_session_response_model(row))

    # List sessions
    if not session_id and method == "GET":
        models = [gateway_session_response_model(row) for row in running_sessions.values()]
        return respond(200, models)

    if session_id not in running_sessions:
        raise HTTPError(404, message="Session not found: %s" % session_id)
    row = running_sessions[session_id]

    # Fetch session
    if method == "GET":
        if gateway_session_model.get("get_fails"):
            # Kernel Gateway <= 3.0.1 and Enterprise Gateway fail to serve single sessions.
            raise HTTPError(500, message="Unhandled error")
        return respond(200, gateway_session_response_model(row))

    # Update session
    if method == "PATCH":
        json_body = json.loads(body)
        for column in ("path", "name", "type"):
            if column in json_body:
                row[column] = json_body[column]
        new_kernel_id = (json_body.get("kernel") or {}).get("id")
        if new_kernel_id and new_kernel_id != row["kernel_id"]:
            if new_kernel_id not in running_kernels:
                raise HTTPError(400, message="No such kernel: %s" % new_kernel_id)
            # Like the gateway, shut down the session's previous kernel.
            running_kernels.pop(row["kernel_id"], None)
            row["kernel_id"] = new_kernel_id
        return respond(200, gateway_session_response_model(row))

    # Delete session (and its kernel)
    if method == "DELETE":
        running_kernels.pop(row["kernel_id"], None)
        running_sessions.pop(session_id)
        return respond(204)

    raise HTTPError(405, message="Unexpected session request: %s %s" % (method, endpoint))


mocked_gateway = patch("jupyter_server.gateway.managers.gateway_request", mock_gateway_request)
mock_gateway_ws_url = "ws://mock-gateway-server:8889"
mock_gateway_url = "http://mock-gateway-server:8889"
mock_http_user = "alice"


def mock_websocket_create_connection(recv_side_effect=None):
    def helper(*args, **kwargs):
        mock = MagicMock()
        mock.recv = MagicMock(side_effect=recv_side_effect)
        return mock

    return helper


class CustomTestTokenRenewer(GatewayTokenRenewerBase):  # type:ignore[misc]
    TEST_EXPECTED_TOKEN_VALUE = "Use this token value: 42"

    # The following are configured by the config test to ensure they flow
    # configured to: 42
    config_var_1: int = Int(config=True)  # type:ignore[assignment]
    # configured to: "Use this token value: "
    config_var_2: str = Unicode(config=True)  # type:ignore[assignment]

    def get_token(
        self, auth_header_key: str, auth_scheme: str | None, auth_token: str, **kwargs: Any
    ) -> str:
        return f"{self.config_var_2}{self.config_var_1}"


@pytest.fixture
def jp_server_config():
    return Config(
        {"CustomTestTokenRenewer": {"config_var_1": 42, "config_var_2": "Use this token value: "}}
    )


@pytest.fixture
def init_gateway(monkeypatch):
    """Initializes the server for use as a gateway client."""
    # Clear the singleton first since previous tests may not have used a gateway.
    GatewayClient.clear_instance()
    monkeypatch.setenv("JUPYTER_GATEWAY_URL", mock_gateway_url)
    monkeypatch.setenv("JUPYTER_GATEWAY_HTTP_USER", mock_http_user)
    monkeypatch.setenv("JUPYTER_GATEWAY_REQUEST_TIMEOUT", "44.4")
    monkeypatch.setenv("JUPYTER_GATEWAY_CONNECT_TIMEOUT", "44.4")
    monkeypatch.setenv("JUPYTER_GATEWAY_LAUNCH_TIMEOUT_PAD", "1.1")
    monkeypatch.setenv("JUPYTER_GATEWAY_ACCEPT_COOKIES", "false")
    monkeypatch.setenv("JUPYTER_GATEWAY_ENV_WHITELIST", "FOO,BAR")
    monkeypatch.setenv("FOO", "foo")
    monkeypatch.setenv("BAR", "bar")
    monkeypatch.setenv("BAZ", "baz")
    yield
    GatewayClient.clear_instance()


async def test_gateway_env_options(init_gateway, jp_serverapp):
    assert jp_serverapp.gateway_config.gateway_enabled is True
    assert jp_serverapp.gateway_config.url == mock_gateway_url
    assert jp_serverapp.gateway_config.http_user == mock_http_user
    assert (
        jp_serverapp.gateway_config.connect_timeout == jp_serverapp.gateway_config.request_timeout
    )
    assert jp_serverapp.gateway_config.connect_timeout == 44.4
    assert jp_serverapp.gateway_config.launch_timeout_pad == 1.1
    assert jp_serverapp.gateway_config.accept_cookies is False
    assert jp_serverapp.gateway_config.allowed_envs == "FOO,BAR"

    GatewayClient.instance().init_connection_args()
    assert GatewayClient.instance().KERNEL_LAUNCH_TIMEOUT == 43


def test_gateway_cli_options(jp_configurable_serverapp, capsys):
    argv = [
        "--gateway-url=" + mock_gateway_url,
        "--GatewayClient.http_user=" + mock_http_user,
        "--GatewayClient.connect_timeout=44.4",
        "--GatewayClient.request_timeout=96.0",
        "--GatewayClient.launch_timeout_pad=5.1",
        "--GatewayClient.env_whitelist=FOO,BAR",
    ]

    GatewayClient.clear_instance()
    app = jp_configurable_serverapp(argv=argv)

    assert app.gateway_config.gateway_enabled is True
    assert app.gateway_config.url == mock_gateway_url
    assert app.gateway_config.http_user == mock_http_user
    assert app.gateway_config.connect_timeout == 44.4
    assert app.gateway_config.request_timeout == 96.0
    assert app.gateway_config.launch_timeout_pad == 5.1
    assert app.gateway_config.gateway_token_renewer_class == NoOpTokenRenewer
    assert app.gateway_config.allowed_envs == "FOO,BAR"
    captured = capsys.readouterr()
    assert (
        "env_whitelist is deprecated in jupyter_server 2.0, use GatewayClient.allowed_envs"
        in captured.err
    )
    gw_client = GatewayClient.instance()
    gw_client.init_connection_args()
    assert (
        gw_client.KERNEL_LAUNCH_TIMEOUT == 90
    )  # Ensure KLT gets set from request-timeout - launch_timeout_pad
    GatewayClient.clear_instance()


@pytest.mark.parametrize(
    "renewer_type,initial_auth_token", [("default", ""), ("custom", None), ("custom", "")]
)
def test_token_renewer_config(
    jp_server_config, jp_configurable_serverapp, renewer_type, initial_auth_token
):
    argv = ["--gateway-url=" + mock_gateway_url]
    if renewer_type == "custom":
        argv.append(
            "--GatewayClient.gateway_token_renewer_class=tests.test_gateway.CustomTestTokenRenewer"
        )
    if initial_auth_token is None:
        argv.append("--GatewayClient.auth_token=None")

    GatewayClient.clear_instance()
    app = jp_configurable_serverapp(argv=argv)

    assert app.gateway_config.gateway_enabled is True
    assert app.gateway_config.url == mock_gateway_url
    gw_client = GatewayClient.instance()
    gw_client.init_connection_args()
    assert isinstance(gw_client.gateway_token_renewer, GatewayTokenRenewerBase)
    if renewer_type == "default":
        assert isinstance(gw_client.gateway_token_renewer, NoOpTokenRenewer)
        token = gw_client.gateway_token_renewer.get_token(
            gw_client.auth_header_key, gw_client.auth_scheme, gw_client.auth_token or ""
        )
        assert token == gw_client.auth_token
    else:
        assert isinstance(gw_client.gateway_token_renewer, CustomTestTokenRenewer)
        token = gw_client.gateway_token_renewer.get_token(
            gw_client.auth_header_key, gw_client.auth_scheme, gw_client.auth_token or ""
        )
        assert token == CustomTestTokenRenewer.TEST_EXPECTED_TOKEN_VALUE
    gw_client.load_connection_args()
    if renewer_type == "default" or initial_auth_token is None:
        assert gw_client.auth_token == initial_auth_token
    else:
        assert gw_client.auth_token == CustomTestTokenRenewer.TEST_EXPECTED_TOKEN_VALUE


@pytest.mark.parametrize(
    "request_timeout,kernel_launch_timeout,expected_request_timeout,expected_kernel_launch_timeout",
    [(50, 10, 50, 45), (10, 50, 55, 50)],
)
def test_gateway_request_timeout_pad_option(
    jp_configurable_serverapp,
    monkeypatch,
    request_timeout,
    kernel_launch_timeout,
    expected_request_timeout,
    expected_kernel_launch_timeout,
):
    argv = [
        f"--GatewayClient.request_timeout={request_timeout}",
        "--GatewayClient.launch_timeout_pad=5",
    ]

    GatewayClient.clear_instance()
    app = jp_configurable_serverapp(argv=argv)

    monkeypatch.setattr(GatewayClient, "KERNEL_LAUNCH_TIMEOUT", kernel_launch_timeout)
    GatewayClient.instance().init_connection_args()

    assert app.gateway_config.request_timeout == expected_request_timeout
    assert expected_kernel_launch_timeout == GatewayClient.instance().KERNEL_LAUNCH_TIMEOUT

    GatewayClient.clear_instance()


@pytest.mark.parametrize(
    "accept_cookies,expire_arg,expire_param,existing_cookies",
    [
        (False, None, 0, "EXISTING=1"),
        (True, None, 0, "EXISTING=1"),
        (True, "expires", 180, None),
        (True, "Max-Age", -360, "EXISTING=1"),
    ],
)
def test_gateway_request_with_expiring_cookies(
    jp_configurable_serverapp,
    accept_cookies,
    expire_arg,
    expire_param,
    existing_cookies,
):
    argv = [f"--GatewayClient.accept_cookies={accept_cookies}"]

    GatewayClient.clear_instance()
    _ = jp_configurable_serverapp(argv=argv)

    test_expiration = bool(expire_param < 0)
    # Create mock headers with Set-Cookie values
    headers = HTTPHeaders()
    cookie_value = "SERVERID=1234567; Path=/; HttpOnly"
    if expire_arg == "expires":
        # Convert expire_param to a string in the format of "Expires: <date>" (RFC 7231)
        expire_param = (datetime.now(tz=timezone.utc) + timedelta(seconds=expire_param)).strftime(
            "%a, %d %b %Y %H:%M:%S GMT"
        )
        cookie_value = f"SERVERID=1234567; Path=/; expires={expire_param}; HttpOnly"
    elif expire_arg == "Max-Age":
        cookie_value = f"SERVERID=1234567; Path=/; Max-Age={expire_param}; HttpOnly"

    # Add a second cookie to test comma-separated cookies
    headers.add("Set-Cookie", cookie_value)
    headers.add("Set-Cookie", "ADDITIONAL_COOKIE=8901234; Path=/; HttpOnly")

    headers_list = headers.get_list("Set-Cookie")
    print(headers_list)

    GatewayClient.instance().update_cookies(headers)

    args = {}
    if existing_cookies:
        args["headers"] = {"Cookie": existing_cookies}

    connection_args = GatewayClient.instance().load_connection_args(**args)

    if not accept_cookies or test_expiration:
        # The first condition ensure the response cookie is not accepted,
        # the second condition ensures that the cookie is not accepted if it is expired.
        assert "SERVERID" not in connection_args["headers"].get("Cookie")
    else:
        # The cookie is accepted if it is not expired and accept_cookies is True.
        assert "SERVERID" in connection_args["headers"].get("Cookie", "")

    if existing_cookies:
        assert "EXISTING" in connection_args["headers"].get("Cookie", "")

    GatewayClient.clear_instance()


async def test_gateway_class_mappings(init_gateway, jp_serverapp):
    # Ensure appropriate class mappings are in place.
    assert jp_serverapp.kernel_manager_class.__name__ == "GatewayMappingKernelManager"
    assert jp_serverapp.session_manager_class.__name__ == "GatewaySessionManager"
    assert jp_serverapp.kernel_spec_manager_class.__name__ == "GatewayKernelSpecManager"


async def test_gateway_get_kernelspecs(init_gateway, jp_fetch, jp_serverapp):
    # Validate that kernelspecs come from gateway.
    with mocked_gateway:
        r = await jp_fetch("api", "kernelspecs", method="GET")
        assert r.code == 200
        content = json.loads(r.body.decode("utf-8"))
        kspecs = content.get("kernelspecs")
        assert len(kspecs) == 2
        assert kspecs.get("kspec_bar").get("name") == "kspec_bar"
        assert (
            kspecs.get("kspec_bar").get("resources")["logo-64x64"].startswith(jp_serverapp.base_url)
        )


async def test_gateway_get_named_kernelspec(init_gateway, jp_fetch):
    # Validate that a specific kernelspec can be retrieved from gateway (and an invalid spec can't)
    with mocked_gateway:
        r = await jp_fetch("api", "kernelspecs", "kspec_foo", method="GET")
        assert r.code == 200
        kspec_foo = json.loads(r.body.decode("utf-8"))
        assert kspec_foo.get("name") == "kspec_foo"

        r = await jp_fetch("kernelspecs", "kspec_foo", "logo-64x64.png", method="GET")
        assert r.code == 200
        assert r.body == b"foo"
        assert r.headers["content-type"] == "image/png"

        with pytest.raises(tornado.httpclient.HTTPClientError) as e:
            await jp_fetch("api", "kernelspecs", "no_such_spec", method="GET")
        assert expected_http_error(e, 404)


@pytest.mark.parametrize("cull_kernel", [False, True])
async def test_gateway_session_lifecycle(init_gateway, jp_root_dir, jp_fetch, cull_kernel):
    # Validate session lifecycle functions; create and delete.

    # create
    session_id, kernel_id = await create_session(jp_fetch, "kspec_foo")

    # ensure kernel still considered running
    assert await is_session_active(jp_fetch, session_id) is True

    # interrupt
    await interrupt_kernel(jp_fetch, kernel_id)

    # ensure kernel still considered running
    assert await is_session_active(jp_fetch, session_id) is True

    # restart
    await restart_kernel(jp_fetch, kernel_id)

    assert await is_session_active(jp_fetch, session_id) is True

    omitted_kernels[kernel_id] = True
    if cull_kernel:
        running_kernels.pop(kernel_id)

    # fetch kernel and session and ensure not considered running
    assert await is_kernel_running(jp_fetch, kernel_id) is not cull_kernel
    assert await is_session_active(jp_fetch, session_id) is not cull_kernel

    # delete session.  If culled, ensure 404 is raised
    if cull_kernel:
        with pytest.raises(tornado.httpclient.HTTPClientError) as e:
            await delete_session(jp_fetch, session_id)
        assert expected_http_error(e, 404)
    else:
        await delete_session(jp_fetch, session_id)

    assert await is_session_active(jp_fetch, session_id) is False


@pytest.mark.parametrize("cull_kernel", [False, True])
async def test_gateway_kernel_lifecycle(
    init_gateway,
    jp_configurable_serverapp,
    jp_read_emitted_events,
    jp_event_handler,
    jp_ws_fetch,
    jp_fetch,
    cull_kernel,
):
    # Validate kernel lifecycle functions; create, interrupt, restart and delete.

    app = jp_configurable_serverapp()
    app.event_logger.register_handler(jp_event_handler)

    # create
    kernel_id = await create_kernel(jp_fetch, "kspec_bar")

    output = jp_read_emitted_events()[0]
    assert "action" in output and output["action"] == "start"
    assert "msg" in output
    assert "kernel_id" in output and kernel_id == output["kernel_id"]
    assert "status" in output and output["status"] == "success"

    # ensure kernel still considered running
    assert await is_kernel_running(jp_fetch, kernel_id) is True

    ws = await jp_ws_fetch("api", "kernels", kernel_id, "channels")
    ws.ping()
    ws.write_message(b"hi")
    ws.on_message(b"hi")
    ws.close()

    # interrupt
    await interrupt_kernel(jp_fetch, kernel_id)

    output = jp_read_emitted_events()[0]
    assert "action" in output and output["action"] == "interrupt"
    assert "msg" in output
    assert "kernel_id" in output and kernel_id == output["kernel_id"]
    assert "status" in output and output["status"] == "success"

    # ensure kernel still considered running
    assert await is_kernel_running(jp_fetch, kernel_id) is True

    # restart
    await restart_kernel(jp_fetch, kernel_id)

    output = jp_read_emitted_events()[0]
    assert "action" in output and output["action"] == "restart"
    assert "msg" in output
    assert "kernel_id" in output and kernel_id == output["kernel_id"]
    assert "status" in output and output["status"] == "success"

    # ensure kernel still considered running
    assert await is_kernel_running(jp_fetch, kernel_id) is True

    omitted_kernels[kernel_id] = True
    if cull_kernel:
        running_kernels.pop(kernel_id)

    # fetch kernel and session and ensure not considered running
    assert await is_kernel_running(jp_fetch, kernel_id) is not cull_kernel

    # delete kernel.  If culled, ensure 404 is raised
    if cull_kernel:
        with pytest.raises(tornado.httpclient.HTTPClientError) as e:
            await delete_kernel(jp_fetch, kernel_id)
        assert expected_http_error(e, 404)
    else:
        await delete_kernel(jp_fetch, kernel_id)

        output = jp_read_emitted_events()[0]
        assert "action" in output and output["action"] == "shutdown"
        assert "msg" in output
        assert "kernel_id" in output and kernel_id == output["kernel_id"]
        assert "status" in output and output["status"] == "success"

    assert await is_kernel_running(jp_fetch, kernel_id) is False


@pytest.mark.parametrize("missing_kernel", [True, False])
async def test_gateway_shutdown(init_gateway, jp_serverapp, jp_fetch, missing_kernel):
    # Validate server shutdown when multiple gateway kernels are present or
    # we've lost track of at least one (missing) kernel

    # create two kernels
    k1 = await create_kernel(jp_fetch, "kspec_bar")
    k2 = await create_kernel(jp_fetch, "kspec_bar")

    # ensure they're considered running
    assert await is_kernel_running(jp_fetch, k1) is True
    assert await is_kernel_running(jp_fetch, k2) is True

    if missing_kernel:
        running_kernels.pop(k1)  # "terminate" kernel w/o our knowledge

    with mocked_gateway:
        await jp_serverapp.kernel_manager.shutdown_all()

    assert await is_kernel_running(jp_fetch, k1) is False
    assert await is_kernel_running(jp_fetch, k2) is False


def test_gateway_session_forwarding_cli_options(jp_configurable_serverapp):
    managed_session_manager = "jupyter_server.gateway.managers.GatewayManagedSessionManager"
    GatewayClient.clear_instance()
    app = jp_configurable_serverapp(
        argv=[
            "--gateway-url=" + mock_gateway_url,
            "--ServerApp.session_manager_class=" + managed_session_manager,
            "--GatewayClient.sessions_endpoint=/custom/sessions",
        ]
    )
    assert isinstance(app.session_manager, GatewayManagedSessionManager)
    assert app.session_manager.sessions_url == mock_gateway_url + "/custom/sessions"
    GatewayClient.clear_instance()


async def test_gateway_session_forwarding_default_off(init_gateway, jp_serverapp, jp_fetch):
    # By default, sessions are kept in the server's session database and the
    # gateway's sessions endpoint is never used.
    assert type(jp_serverapp.session_manager) is GatewaySessionManager
    gateway_session_requests.clear()

    session_id, kernel_id = await create_session(jp_fetch, "kspec_foo")
    assert await is_session_active(jp_fetch, session_id) is True
    rows = jp_serverapp.session_manager.cursor.execute("SELECT session_id FROM session").fetchall()
    assert [row["session_id"] for row in rows] == [session_id]
    await delete_session(jp_fetch, session_id)

    assert gateway_session_requests == []
    assert running_sessions == {}


@pytest.fixture
def forward_sessions(init_gateway, jp_serverapp):
    """Use GatewayManagedSessionManager and reset the mocked gateway's session state."""
    default_manager = jp_serverapp.session_manager
    manager = GatewayManagedSessionManager(
        parent=jp_serverapp,
        log=jp_serverapp.log,
        kernel_manager=jp_serverapp.kernel_manager,
        contents_manager=jp_serverapp.contents_manager,
    )
    jp_serverapp.session_manager = manager
    jp_serverapp.web_app.settings["session_manager"] = manager
    running_sessions.clear()
    gateway_session_requests.clear()
    yield manager
    jp_serverapp.session_manager = default_manager
    jp_serverapp.web_app.settings["session_manager"] = default_manager
    gateway_session_model["legacy"] = True
    gateway_session_model.pop("get_fails", None)
    for row in running_sessions.values():
        running_kernels.pop(row["kernel_id"], None)
    running_sessions.clear()


@pytest.mark.parametrize("legacy", [True, False])
async def test_gateway_session_forwarding_crud(
    forward_sessions, jp_serverapp, jp_fetch, monkeypatch, legacy
):
    gateway_session_model["legacy"] = legacy
    km = jp_serverapp.kernel_manager
    expected_name = None if legacy else "fwd.ipynb"

    with mocked_gateway:
        # create
        body = json.dumps(
            {
                "path": "fwd.ipynb",
                "name": "fwd.ipynb",
                "type": "notebook",
                "kernel": {"name": "kspec_foo"},
            }
        )
        r = await jp_fetch("api", "sessions", method="POST", body=body)
        assert r.code == 201
        model = json.loads(r.body.decode("utf-8"))
        session_id = model["id"]
        kernel_id = model["kernel"]["id"]
        assert model["path"] == "fwd.ipynb"
        assert model["name"] == expected_name
        assert model["type"] == "notebook"
        assert model["notebook"] == {"path": "fwd.ipynb", "name": expected_name}
        assert model["kernel"] == running_kernels[kernel_id]
        assert model["kernel"]["name"] == "kspec_foo"
        assert r.headers["Location"].endswith("/api/sessions/" + session_id)
        # The session lives on the gateway, not in the server's session database...
        assert list(running_sessions) == [session_id]
        assert running_sessions[session_id]["kernel_id"] == kernel_id
        assert forward_sessions.cursor.execute("SELECT * FROM session").fetchall() == []
        # ...and its gateway kernel is tracked by the kernel manager.
        assert kernel_id in km

        # creating a session for an existing path returns the existing session
        r = await jp_fetch("api", "sessions", method="POST", body=body)
        assert r.code == 201
        assert json.loads(r.body.decode("utf-8"))["id"] == session_id
        assert list(running_sessions) == [session_id]

        # get
        r = await jp_fetch("api", "sessions", session_id, method="GET")
        assert json.loads(r.body.decode("utf-8")) == model
        assert ("GET", f"{mock_gateway_url}/api/sessions/{session_id}") in gateway_session_requests

        # list
        r = await jp_fetch("api", "sessions", method="GET")
        assert json.loads(r.body.decode("utf-8")) == [model]

        # update path
        r = await jp_fetch(
            "api", "sessions", session_id, method="PATCH", body=json.dumps({"path": "new.ipynb"})
        )
        model = json.loads(r.body.decode("utf-8"))
        assert model["path"] == "new.ipynb"
        assert model["notebook"]["path"] == "new.ipynb"
        assert running_sessions[session_id]["path"] == "new.ipynb"

        # update kernel: a new kernel is started on the gateway and the session points to it
        monkeypatch.setenv("KERNEL_KSPEC_NAME", "kspec_bar")
        r = await jp_fetch(
            "api",
            "sessions",
            session_id,
            method="PATCH",
            body=json.dumps({"kernel": {"name": "kspec_bar"}}),
        )
        model = json.loads(r.body.decode("utf-8"))
        new_kernel_id = model["kernel"]["id"]
        assert new_kernel_id != kernel_id
        assert model["kernel"]["name"] == "kspec_bar"
        assert running_sessions[session_id]["kernel_id"] == new_kernel_id
        assert kernel_id not in running_kernels
        assert kernel_id not in km
        assert new_kernel_id in km

        # delete
        r = await jp_fetch("api", "sessions", session_id, method="DELETE")
        assert r.code == 204
        assert running_sessions == {}
        assert new_kernel_id not in running_kernels
        assert new_kernel_id not in km

        with pytest.raises(tornado.httpclient.HTTPClientError) as e:
            await jp_fetch("api", "sessions", session_id, method="GET")
        assert expected_http_error(e, 404)

        with pytest.raises(tornado.httpclient.HTTPClientError) as e:
            await jp_fetch("api", "sessions", session_id, method="DELETE")
        assert expected_http_error(e, 404)

        r = await jp_fetch("api", "sessions", method="GET")
        assert json.loads(r.body.decode("utf-8")) == []


async def test_gateway_session_forwarding_get_by_column(forward_sessions):
    sm = forward_sessions
    with mocked_gateway:
        model = await sm.create_session(
            path="console-1", name="Console 1", type="console", kernel_name="kspec_bar"
        )
        # The legacy gateway model only conveys notebook sessions.
        assert model["type"] == "notebook"
        assert await sm.session_exists(path="console-1") is True
        assert await sm.session_exists(path="other") is False
        assert await sm.get_session(path="console-1") == model
        assert await sm.get_session(kernel_id=model["kernel"]["id"]) == model
        with pytest.raises(HTTPError) as e:
            await sm.get_session(path="other")
        assert e.value.status_code == 404
        with pytest.raises(TypeError):
            await sm.get_session(bad_column="x")
        with pytest.raises(TypeError):
            await sm.get_session()
        with pytest.raises(TypeError):
            await sm.update_session(model["id"], bad_column="x")
        # An empty update is a no-op that only checks that the session exists.
        await sm.update_session(model["id"])
        assert ("PATCH", sm._session_url(model["id"])) not in gateway_session_requests
        await sm.delete_session(model["id"])
        assert running_sessions == {}


async def test_gateway_session_forwarding_get_falls_back_to_list(forward_sessions):
    # A gateway that cannot serve GET /api/sessions/{id} still works via the list endpoint.
    sm = forward_sessions
    with mocked_gateway:
        model = await sm.create_session(path="a.ipynb", type="notebook", kernel_name="kspec_foo")
        gateway_session_model["get_fails"] = True
        assert await sm.get_session(session_id=model["id"]) == model
        await sm.delete_session(model["id"])
        assert running_sessions == {}
        with pytest.raises(HTTPError) as e:
            await sm.get_session(session_id=model["id"])
        assert e.value.status_code == 404


async def test_gateway_session_forwarding_tracks_unknown_kernels(
    forward_sessions, jp_serverapp, jp_fetch
):
    # A session created on the gateway by someone else (e.g., a previous server
    # instance) is listed and its kernel becomes tracked by the kernel manager.
    kernel = generate_model("kspec_foo")
    running_kernels[kernel["id"]] = kernel
    session_id = str(uuid.uuid4())
    running_sessions[session_id] = {
        "session_id": session_id,
        "path": "other.ipynb",
        "name": None,
        "type": "notebook",
        "kernel_id": kernel["id"],
    }
    assert kernel["id"] not in jp_serverapp.kernel_manager

    with mocked_gateway:
        r = await jp_fetch("api", "sessions", method="GET")
        sessions = json.loads(r.body.decode("utf-8"))
        assert [s["id"] for s in sessions] == [session_id]
        assert sessions[0]["path"] == "other.ipynb"
        assert kernel["id"] in jp_serverapp.kernel_manager

        r = await jp_fetch("api", "sessions", session_id, method="DELETE")
        assert r.code == 204
        assert kernel["id"] not in jp_serverapp.kernel_manager


@pytest.mark.parametrize(
    "gateway_model, expected",
    [
        (
            # Kernel Gateway / Enterprise Gateway legacy model
            {"id": "s1", "notebook": {"path": "a/b.ipynb"}, "kernel": {"id": "k1"}},
            {
                "id": "s1",
                "path": "a/b.ipynb",
                "name": None,
                "type": "notebook",
                "kernel": {"id": "k1"},
                "notebook": {"path": "a/b.ipynb", "name": None},
            },
        ),
        (
            # jupyter_server model for a notebook session
            {
                "id": "s2",
                "path": "b.ipynb",
                "name": "b.ipynb",
                "type": "notebook",
                "kernel": {"id": "k2"},
                "notebook": {"path": "b.ipynb", "name": "b.ipynb"},
            },
            {
                "id": "s2",
                "path": "b.ipynb",
                "name": "b.ipynb",
                "type": "notebook",
                "kernel": {"id": "k2"},
                "notebook": {"path": "b.ipynb", "name": "b.ipynb"},
            },
        ),
        (
            # jupyter_server model for a console session
            {"id": "s3", "path": "c", "name": "C", "type": "console", "kernel": {"id": "k3"}},
            {"id": "s3", "path": "c", "name": "C", "type": "console", "kernel": {"id": "k3"}},
        ),
    ],
)
def test_gateway_session_model_normalization(gateway_model, expected):
    assert GatewayManagedSessionManager._normalize_session_model(gateway_model) == expected


@patch("websocket.create_connection", mock_websocket_create_connection(recv_side_effect=Exception))
async def test_kernel_client_response_router_notifies_channel_queue_when_finished(
    init_gateway, jp_serverapp, jp_fetch
):
    # create
    kernel_id = await create_kernel(jp_fetch, "kspec_bar")

    # get kernel manager
    km: GatewayKernelManager = jp_serverapp.kernel_manager.get_kernel(kernel_id)

    # create kernel client
    kc = km.client()

    await ensure_async(kc.start_channels())

    with pytest.raises(RuntimeError):
        await kc.iopub_channel.get_msg(timeout=10)

    all_channels = [
        kc.shell_channel,
        kc.iopub_channel,
        kc.stdin_channel,
        kc.hb_channel,
        kc.control_channel,
    ]
    assert all(channel.response_router_finished for channel in all_channels)

    await ensure_async(kc.stop_channels())

    # delete
    await delete_kernel(jp_fetch, kernel_id)


async def test_channel_queue_get_msg_with_invalid_timeout():
    queue = ChannelQueue("iopub", MagicMock(), logging.getLogger())

    with pytest.raises(ValueError):
        await queue.get_msg(timeout=-1)


async def test_channel_queue_get_msg_raises_empty_after_timeout():
    queue = ChannelQueue("iopub", MagicMock(), logging.getLogger())

    with pytest.raises(Empty):
        await asyncio.wait_for(queue.get_msg(timeout=0.1), 2)


async def test_channel_queue_get_msg_without_timeout():
    queue = ChannelQueue("iopub", MagicMock(), logging.getLogger())

    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(queue.get_msg(timeout=None), 1)


async def test_channel_queue_get_msg_with_existing_item():
    sent_message = {"msg_id": 1, "msg_type": 2}
    queue = ChannelQueue("iopub", MagicMock(), logging.getLogger())
    queue.put_nowait(sent_message)

    received_message = await asyncio.wait_for(queue.get_msg(timeout=None), 1)

    assert received_message == sent_message


async def test_channel_queue_get_msg_when_response_router_had_finished():
    queue = ChannelQueue("iopub", MagicMock(), logging.getLogger())
    queue.response_router_finished = True

    with pytest.raises(RuntimeError):
        await queue.get_msg()


class MockWebSocketClientConnection(tornado.websocket.WebSocketClientConnection):
    def __init__(self, *args, **kwargs):
        self._msgs: Queue = Queue(2)
        self._msgs.put_nowait('{"msg_type": "status", "content": {"execution_state": "starting"}}')

    def write_message(self, message, *args, **kwargs):
        return self._msgs.put(message)

    def read_message(self, *args, **kwargs):
        return self._msgs.get()


def mock_websocket_connect():
    def helper(request):
        fut: Future = Future()
        mock_client = MockWebSocketClientConnection()
        fut.set_result(mock_client)
        return fut

    return helper


@patch("tornado.websocket.websocket_connect", mock_websocket_connect())
async def test_websocket_connection_closed(init_gateway, jp_serverapp, jp_fetch, caplog):
    # Create the kernel and get the kernel manager...
    kernel_id = await create_kernel(jp_fetch, "kspec_foo")
    km: GatewayKernelManager = jp_serverapp.kernel_manager.get_kernel(kernel_id)

    # Create the KernelWebsocketHandler...
    request = http_request("foo", "GET")
    request.connection = MagicMock()
    handler = KernelWebsocketHandler(jp_serverapp.web_app, request)

    # Force the websocket handler to raise a closed error if we try to write a message
    # to the client.
    handler.ws_connection = MagicMock()
    handler.ws_connection.is_closing = lambda: True

    # Create the GatewayWebSocketConnection and attach it to the handler...
    with mocked_gateway:
        conn = GatewayWebSocketConnection(parent=km, websocket_handler=handler)
        handler.connection = conn
        await conn.connect()

        # Processing websocket messages happens in separate coroutines and any
        # errors in that process will show up in logs, but not bubble up to the
        # caller.
        #
        # To check for these, we wait for the server to stop and then check the
        # logs for errors.
        await jp_serverapp._cleanup()
        for _, level, message in caplog.record_tuples:
            if level >= logging.ERROR:
                pytest.fail(f"Logs contain an error: {message}")


@patch("tornado.websocket.websocket_connect", mock_websocket_connect())
async def test_websocket_connection_with_session_id(init_gateway, jp_serverapp, jp_fetch, caplog):
    # Create the session and kernel and get the kernel manager...
    kernel_id = await create_kernel(jp_fetch, "kspec_foo")
    km: GatewayKernelManager = jp_serverapp.kernel_manager.get_kernel(kernel_id)

    # Create the KernelWebsocketHandler...
    request = http_request("foo", "GET")
    request.connection = MagicMock()
    handler = KernelWebsocketHandler(jp_serverapp.web_app, request)
    # Create the GatewayWebSocketConnection and attach it to the handler...
    with mocked_gateway:
        conn = GatewayWebSocketConnection(parent=km, websocket_handler=handler)
        handler.connection = conn
        await conn.connect()
        assert conn.session_id != None
        expected_ws_url = (
            f"{mock_gateway_ws_url}/api/kernels/{kernel_id}/channels?session_id={conn.session_id}"
        )
        assert expected_ws_url in caplog.text, (
            "WebSocket URL does not contain the expected session_id."
        )

        # Processing websocket messages happens in separate coroutines and any
        # errors in that process will show up in logs, but not bubble up to the
        # caller.
        #
        # To check for these, we wait for the server to stop and then check the
        # logs for errors.
        await jp_serverapp._cleanup()
        for _, level, message in caplog.record_tuples:
            if level >= logging.ERROR:
                pytest.fail(f"Logs contain an error: {message}")


def test_gateway_httperror_percent_not_doubled():
    """Verify that % characters in gateway URLs are not doubled in error messages.

    Tornado's HTTPError escapes '%' in log_message when called without trailing
    args (replacing '%' with '%%'). By using '%s' placeholders with separate
    args, gateway error messages preserve URLs that contain percent-encoded
    characters such as 'http://host/?q=a%3Db'. Regression test for #1503.
    """
    url = "http://gateway-host/api?redirect=http%3A%2F%2Fexample.com"

    # Without args: Tornado doubles '%' in log_message.
    error_no_args = HTTPError(503, f"Gateway url '{url}' is unreachable.")
    assert "%%" in error_no_args.log_message  # Tornado's escaping in effect

    # With '%s' placeholder + args: log_message is kept as-is, URL goes to args.
    error_with_args = HTTPError(503, "Gateway url '%s' is unreachable.", url)
    assert "%%" not in error_with_args.log_message
    assert url in error_with_args.args


#
# Test methods below...
#


async def is_session_active(jp_fetch, session_id):
    """Issues request to get the set of running kernels"""
    with mocked_gateway:
        # Get list of running kernels
        r = await jp_fetch("api", "sessions", method="GET")
        assert r.code == 200
        sessions = json.loads(r.body.decode("utf-8"))
        assert len(sessions) == len(running_kernels)  # Use running_kernels as truth
        return any(model.get("id") == session_id for model in sessions)


async def create_session(jp_fetch, kernel_name):
    """Creates a session for a kernel.  The session is created against the server
    which then uses the gateway for kernel management.
    """
    with mocked_gateway:
        nb_path = "/testgw.ipynb"
        body = json.dumps(
            {"path": str(nb_path), "type": "notebook", "kernel": {"name": kernel_name}}
        )

        # add a KERNEL_ value to the current env and we'll ensure that that value exists in the mocked method
        os.environ["KERNEL_KSPEC_NAME"] = kernel_name

        # Create the kernel... (also tests get_kernel)
        r = await jp_fetch("api", "sessions", method="POST", body=body)
        assert r.code == 201
        model = json.loads(r.body.decode("utf-8"))
        assert model.get("path") == str(nb_path)
        kernel_id = model.get("kernel").get("id")
        # ensure its in the running_kernels and name matches.
        running_kernel = running_kernels.get(kernel_id)
        assert running_kernel is not None
        assert kernel_id == running_kernel.get("id")
        assert model.get("kernel").get("name") == running_kernel.get("name")
        session_id = model.get("id")

        # restore env
        os.environ.pop("KERNEL_KSPEC_NAME")
        return session_id, kernel_id


async def delete_session(jp_fetch, session_id):
    """Deletes a session corresponding to the given session id."""
    with mocked_gateway:
        # Delete the session (and kernel)
        r = await jp_fetch("api", "sessions", session_id, method="DELETE")
        assert r.code == 204
        assert r.reason == "No Content"


async def is_kernel_running(jp_fetch, kernel_id):
    """Issues request to get the set of running kernels"""
    with mocked_gateway:
        # Get list of running kernels
        r = await jp_fetch("api", "kernels", method="GET")
        assert r.code == 200
        kernels = json.loads(r.body.decode("utf-8"))
        assert len(kernels) == len(running_kernels)
        return any(model.get("id") == kernel_id for model in kernels)


async def create_kernel(jp_fetch, kernel_name):
    """Issues request to restart the given kernel"""
    with mocked_gateway:
        body = json.dumps({"name": kernel_name})

        # add a KERNEL_ value to the current env and we'll ensure that that value exists in the mocked method
        os.environ["KERNEL_KSPEC_NAME"] = kernel_name

        r = await jp_fetch("api", "kernels", method="POST", body=body)
        assert r.code == 201
        model = json.loads(r.body.decode("utf-8"))
        kernel_id = model.get("id")
        # ensure its in the running_kernels and name matches.
        running_kernel = running_kernels.get(kernel_id)
        assert running_kernel is not None
        assert kernel_id == running_kernel.get("id")
        assert model.get("name") == kernel_name

        # restore env
        os.environ.pop("KERNEL_KSPEC_NAME")
        return kernel_id


async def interrupt_kernel(jp_fetch, kernel_id):
    """Issues request to interrupt the given kernel"""
    with mocked_gateway:
        r = await jp_fetch(
            "api",
            "kernels",
            kernel_id,
            "interrupt",
            method="POST",
            allow_nonstandard_methods=True,
        )
        assert r.code == 204
        assert r.reason == "No Content"


async def restart_kernel(jp_fetch, kernel_id):
    """Issues request to restart the given kernel"""
    with mocked_gateway:
        r = await jp_fetch(
            "api",
            "kernels",
            kernel_id,
            "restart",
            method="POST",
            allow_nonstandard_methods=True,
        )
        assert r.code == 200
        model = json.loads(r.body.decode("utf-8"))
        restarted_kernel_id = model.get("id")
        # ensure its in the running_kernels and name matches.
        running_kernel = running_kernels.get(restarted_kernel_id)
        assert running_kernel is not None
        assert restarted_kernel_id == running_kernel.get("id")
        assert model.get("name") == running_kernel.get("name")


async def delete_kernel(jp_fetch, kernel_id):
    """Deletes kernel corresponding to the given kernel id."""
    with mocked_gateway:
        # Delete the session (and kernel)
        r = await jp_fetch("api", "kernels", kernel_id, method="DELETE")
        assert r.code == 204
        assert r.reason == "No Content"
