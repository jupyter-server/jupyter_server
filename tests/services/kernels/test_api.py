import asyncio
import json
import os
import time
import warnings

import ipykernel
import jupyter_client
import pytest
import tornado
from jupyter_client.kernelspec import NATIVE_KERNEL_NAME
from tornado.httpclient import HTTPClientError

from jupyter_server.utils import url_path_join

from ...utils import expected_http_error

TEST_TIMEOUT = 60


@pytest.fixture(autouse=True)
def suppress_deprecation_warnings():
    with warnings.catch_warnings():
        warnings.filterwarnings(
            "ignore",
            message="The synchronous MappingKernelManager",
            category=DeprecationWarning,
        )
        yield


@pytest.fixture
def pending_kernel_is_ready(jp_serverapp):
    async def _(kernel_id, ready=None):
        km = jp_serverapp.kernel_manager
        if getattr(km, "use_pending_kernels", False):
            kernel = km.get_kernel(kernel_id)
            if getattr(kernel, "ready", None):
                new_ready = kernel.ready
                # Make sure we get a new ready promise (for a restart)
                while new_ready == ready:
                    await asyncio.sleep(0.1)
                if not isinstance(new_ready, asyncio.Future):
                    new_ready = asyncio.wrap_future(new_ready)
                await new_ready
                return new_ready

    return _


configs: list = [
    {
        "ServerApp": {
            "kernel_manager_class": "jupyter_server.services.kernels.kernelmanager.MappingKernelManager"
        }
    },
    {
        "ServerApp": {
            "kernel_manager_class": "jupyter_server.services.kernels.kernelmanager.AsyncMappingKernelManager"
        }
    },
]


# Pending kernels was released in Jupyter Client 7.1
# It is currently broken on Windows (Jan 2022). When fixed, we can remove the Windows check.
# See https://github.com/jupyter-server/jupyter_server/issues/672
if os.name != "nt" and jupyter_client._version.version_info >= (7, 1):
    # Add a pending kernels condition
    c = {
        "ServerApp": {
            "kernel_manager_class": "jupyter_server.services.kernels.kernelmanager.AsyncMappingKernelManager"
        },
        "AsyncMappingKernelManager": {"use_pending_kernels": True},
    }
    configs.append(c)


@pytest.fixture(params=configs)
def jp_server_config(request):
    return request.param


async def test_no_kernels(jp_fetch):
    r = await jp_fetch("api", "kernels", method="GET")
    kernels = json.loads(r.body.decode())
    assert kernels == []


@pytest.mark.timeout(TEST_TIMEOUT)
async def test_default_kernels(jp_fetch, jp_base_url):
    r = await jp_fetch("api", "kernels", method="POST", allow_nonstandard_methods=True)
    kernel = json.loads(r.body.decode())
    assert r.headers["location"] == url_path_join(jp_base_url, "/api/kernels/", kernel["id"])
    assert r.code == 201
    assert isinstance(kernel, dict)

    report_uri = url_path_join(jp_base_url, "/api/security/csp-report")
    expected_csp = "; ".join(
        ["frame-ancestors 'self'", "report-uri " + report_uri, "default-src 'none'"]
    )
    assert r.headers["Content-Security-Policy"] == expected_csp


@pytest.mark.timeout(TEST_TIMEOUT)
async def test_post_kernel_with_client_supplied_id(
    jp_fetch, jp_base_url, jp_serverapp, pending_kernel_is_ready
):
    """``POST /api/kernels { "kernel_id": <uuid>, "name": <kernel_name> }``
    should register a kernel at the supplied id.
    """
    supplied_kernel_id = "11111111-2222-3333-4444-555555555555"
    body = json.dumps({"name": NATIVE_KERNEL_NAME, "kernel_id": supplied_kernel_id})
    r = await jp_fetch("api", "kernels", method="POST", body=body)
    assert r.code == 201
    kernel = json.loads(r.body.decode())
    assert kernel["id"] == supplied_kernel_id
    assert r.headers["location"] == url_path_join(jp_base_url, "/api/kernels/", supplied_kernel_id)
    await pending_kernel_is_ready(supplied_kernel_id)

    # Confirm that ``GET /api/kernels/<id>`` resolves to the same id.
    r = await jp_fetch("api", "kernels", supplied_kernel_id, method="GET")
    assert r.code == 200
    assert json.loads(r.body.decode())["id"] == supplied_kernel_id


@pytest.mark.timeout(TEST_TIMEOUT)
async def test_main_kernel_handler(jp_fetch, jp_base_url, jp_serverapp, pending_kernel_is_ready):
    # Start the first kernel
    r = await jp_fetch(
        "api", "kernels", method="POST", body=json.dumps({"name": NATIVE_KERNEL_NAME})
    )
    kernel1 = json.loads(r.body.decode())
    assert r.headers["location"] == url_path_join(jp_base_url, "/api/kernels/", kernel1["id"])
    assert r.code == 201
    assert isinstance(kernel1, dict)

    report_uri = url_path_join(jp_base_url, "/api/security/csp-report")
    expected_csp = "; ".join(
        ["frame-ancestors 'self'", "report-uri " + report_uri, "default-src 'none'"]
    )
    assert r.headers["Content-Security-Policy"] == expected_csp

    # Check that the kernel is found in the kernel list
    r = await jp_fetch("api", "kernels", method="GET")
    kernel_list = json.loads(r.body.decode())
    assert r.code == 200
    assert isinstance(kernel_list, list)
    assert kernel_list[0]["id"] == kernel1["id"]
    assert kernel_list[0]["name"] == kernel1["name"]
    await pending_kernel_is_ready(kernel1["id"])

    # Start a second kernel
    r = await jp_fetch(
        "api", "kernels", method="POST", body=json.dumps({"name": NATIVE_KERNEL_NAME})
    )
    kernel2 = json.loads(r.body.decode())
    assert isinstance(kernel2, dict)
    await pending_kernel_is_ready(kernel1["id"])

    # Get kernel list again
    r = await jp_fetch("api", "kernels", method="GET")
    kernel_list = json.loads(r.body.decode())
    assert r.code == 200
    assert isinstance(kernel_list, list)
    assert len(kernel_list) == 2

    # Interrupt a kernel
    await pending_kernel_is_ready(kernel2["id"])
    r = await jp_fetch(
        "api",
        "kernels",
        kernel2["id"],
        "interrupt",
        method="POST",
        allow_nonstandard_methods=True,
    )
    assert r.code == 204

    # Restart a kernel
    ready = await pending_kernel_is_ready(kernel2["id"])
    r = await jp_fetch(
        "api",
        "kernels",
        kernel2["id"],
        "restart",
        method="POST",
        allow_nonstandard_methods=True,
    )
    restarted_kernel = json.loads(r.body.decode())
    assert restarted_kernel["id"] == kernel2["id"]
    assert restarted_kernel["name"] == kernel2["name"]
    # Make sure we get a new ready promise
    if ready:
        await pending_kernel_is_ready(kernel2["id"], ready)

    # Start a kernel with a path
    r = await jp_fetch(
        "api",
        "kernels",
        method="POST",
        body=json.dumps({"name": NATIVE_KERNEL_NAME, "path": "/foo"}),
    )
    kernel3 = json.loads(r.body.decode())
    assert isinstance(kernel3, dict)
    await pending_kernel_is_ready(kernel3["id"])


@pytest.mark.skipif(
    ipykernel.version_info < (7, 0),
    reason="requires ipykernel 7, which is not compatible with Python 3.10",
)
@pytest.mark.timeout(TEST_TIMEOUT)
async def test_resolve_path_kernel(jp_fetch, jp_serverapp, jp_root_dir, pending_kernel_is_ready):
    query_path = "hello.py"
    contents = "(irrelevant)"

    # Put the file in a kernel subdirectory
    kernel_root = jp_root_dir / "more" / "path" / "segments"
    kernel_root.mkdir(parents=True)
    kernel_path = kernel_root / query_path
    kernel_path.write_text(contents)

    # Create a kernel in temp path
    r = await jp_fetch(
        "api",
        "kernels",
        method="POST",
        body=json.dumps(
            {"name": NATIVE_KERNEL_NAME, "path": str(kernel_root.relative_to(jp_root_dir))}
        ),
    )
    kernel_id = json.loads(r.body.decode())["id"]
    await pending_kernel_is_ready(kernel_id)

    # Resolve the path
    r = await jp_fetch(
        "api", "resolvePath", params={"kernel": kernel_id, "path": query_path}, method="GET"
    )

    assert r.code == 200
    resolution = json.loads(r.body.decode())
    assert len(resolution["resolved"]) == 1
    path = resolution["resolved"][0]
    assert path["scope"] == "kernel"

    # Should reveal the kernel path (kernel returns posix-style separators)
    assert path["path"] == kernel_path.as_posix()


@pytest.mark.timeout(TEST_TIMEOUT)
async def test_resolve_path_server_traversal(jp_fetch, jp_serverapp, jp_root_dir):
    query_path = "hello.py"
    contents = "(irrelevant)"

    # Put the file above the root dir
    server_path = jp_root_dir / ".." / query_path
    server_path.write_text(contents)

    # Resolve the path
    r = await jp_fetch("api", "resolvePath", params={"path": query_path}, method="GET")

    assert r.code == 200
    resolution = json.loads(r.body.decode())

    # Should NOT disclose file existence on path traversal
    assert len(resolution["resolved"]) == 0


@pytest.mark.timeout(TEST_TIMEOUT)
async def test_resolve_path_server(jp_fetch, jp_serverapp, jp_root_dir):
    query_path = "hello.py"
    contents = "(irrelevant)"

    # Put the file in the root dir
    server_path = jp_root_dir / query_path
    server_path.write_text(contents)

    # Resolve the path
    r = await jp_fetch("api", "resolvePath", params={"path": query_path}, method="GET")

    assert r.code == 200
    resolution = json.loads(r.body.decode())
    assert len(resolution["resolved"]) == 1
    path = resolution["resolved"][0]
    assert path["scope"] == "server"

    # Should NOT reveal server path, just acknowledge the name
    assert path["path"] == server_path.name


@pytest.mark.timeout(TEST_TIMEOUT)
async def test_resolve_path_server_expands_user(jp_fetch, jp_serverapp, jp_root_dir, monkeypatch):
    query_path = "~/my-preferred-dir/foo.py"
    contents = "(irrelevant)"

    monkeypatch.setenv("HOME", str(jp_root_dir))
    monkeypatch.setenv("USERPROFILE", str(jp_root_dir))

    # Put the file under the user's home, which is also the server root.
    server_path = jp_root_dir / "my-preferred-dir" / "foo.py"
    server_path.parent.mkdir(parents=True, exist_ok=True)
    server_path.write_text(contents)

    # Resolve the path
    r = await jp_fetch("api", "resolvePath", params={"path": query_path}, method="GET")

    assert r.code == 200
    resolution = json.loads(r.body.decode())
    assert len(resolution["resolved"]) == 1
    path = resolution["resolved"][0]
    assert path["scope"] == "server"

    # Should resolve home-relative paths to API paths within the server root.
    assert path["path"] == "my-preferred-dir/foo.py"


@pytest.mark.timeout(TEST_TIMEOUT)
async def test_resolve_path_server_expands_user_normalizes_path(
    jp_fetch, jp_serverapp, jp_root_dir, monkeypatch
):
    query_path = "~/my-preferred-dir/../foo.py"
    contents = "(irrelevant)"

    monkeypatch.setenv("HOME", str(jp_root_dir))
    monkeypatch.setenv("USERPROFILE", str(jp_root_dir))

    # Put the file under the user's home, which is also the server root.
    (jp_root_dir / "my-preferred-dir").mkdir()
    server_path = jp_root_dir / "foo.py"
    server_path.write_text(contents)

    # Resolve the path
    r = await jp_fetch("api", "resolvePath", params={"path": query_path}, method="GET")

    assert r.code == 200
    resolution = json.loads(r.body.decode())
    assert len(resolution["resolved"]) == 1
    path = resolution["resolved"][0]
    assert path["scope"] == "server"

    # Should return a normalized API path, not the original path with ".." segments.
    assert path["path"] == "foo.py"


@pytest.mark.timeout(TEST_TIMEOUT)
async def test_resolve_path_server_expands_user_rejects_outside_root(
    jp_fetch, jp_serverapp, jp_root_dir, monkeypatch
):
    query_path = "~/outside-root.py"
    contents = "(irrelevant)"

    home_dir = jp_root_dir.parent / f"{jp_root_dir.name}-home"
    home_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home_dir))
    monkeypatch.setenv("USERPROFILE", str(home_dir))

    # Put the file under the user's home, but outside the server root.
    server_path = home_dir / "outside-root.py"
    server_path.write_text(contents)

    # Resolve the path
    r = await jp_fetch("api", "resolvePath", params={"path": query_path}, method="GET")

    assert r.code == 200
    resolution = json.loads(r.body.decode())

    # Should NOT disclose file existence outside the server root after expansion.
    assert len(resolution["resolved"]) == 0


@pytest.mark.skipif(
    ipykernel.version_info < (7, 0),
    reason="requires ipykernel 7, which is not compatible with Python 3.10",
)
@pytest.mark.timeout(TEST_TIMEOUT)
async def test_resolve_path_server_and_kernel(
    jp_fetch, jp_serverapp, jp_root_dir, pending_kernel_is_ready
):
    query_path = "hello.py"
    contents = "(irrelevant)"

    # Put a file for server in the root and for kernel space in a subdirectory
    kernel_root = jp_root_dir / "more" / "path" / "segments"
    kernel_root.mkdir(parents=True)
    kernel_path = kernel_root / query_path
    kernel_path.write_text(contents)
    server_path = jp_root_dir / query_path
    server_path.write_text(contents)

    # Create a kernel in temp path
    r = await jp_fetch(
        "api",
        "kernels",
        method="POST",
        body=json.dumps(
            {"name": NATIVE_KERNEL_NAME, "path": str(kernel_root.relative_to(jp_root_dir))}
        ),
    )
    kernel_id = json.loads(r.body.decode())["id"]
    await pending_kernel_is_ready(kernel_id)

    # Resolve the path
    r = await jp_fetch(
        "api", "resolvePath", params={"kernel": kernel_id, "path": query_path}, method="GET"
    )
    assert r.code == 200
    resolution = json.loads(r.body.decode())

    # Should present candidates for both server and kernel
    assert len(resolution["resolved"]) == 2, resolution["resolved"]
    assert {k["scope"] for k in resolution["resolved"]} == {"server", "kernel"}


@pytest.mark.timeout(TEST_TIMEOUT)
async def test_resolve_path_missing(jp_fetch, jp_serverapp, jp_root_dir, pending_kernel_is_ready):
    query_path = "hello.py"
    contents = "(irrelevant)"

    # Put a file for server in the root and for kernel space in a subdirectory
    kernel_root = jp_root_dir / "more" / "path" / "segments"
    kernel_root.mkdir(parents=True)
    kernel_path = kernel_root / query_path
    kernel_path.write_text(contents)
    server_path = jp_root_dir / query_path
    server_path.write_text(contents)

    # Create a kernel in temp path
    r = await jp_fetch(
        "api",
        "kernels",
        method="POST",
        body=json.dumps(
            {"name": NATIVE_KERNEL_NAME, "path": str(kernel_root.relative_to(jp_root_dir))}
        ),
    )
    kernel_id = json.loads(r.body.decode())["id"]
    await pending_kernel_is_ready(kernel_id)

    # Resolve the path
    r = await jp_fetch(
        "api", "resolvePath", params={"kernel": kernel_id, "path": "not_hello"}, method="GET"
    )
    assert r.code == 200
    resolution = json.loads(r.body.decode())
    assert len(resolution["resolved"]) == 0


@pytest.mark.timeout(TEST_TIMEOUT)
async def test_resolve_path_missing_kernel_reports_unresolved(jp_fetch, jp_serverapp):
    bad_id = "111-111-111-111-111"
    r = await jp_fetch(
        "api",
        "resolvePath",
        params={"kernel": bad_id, "path": "hello.py"},
        method="GET",
    )
    assert r.code == 200
    resolution = json.loads(r.body.decode())
    assert resolution["resolved"] == []
    assert resolution["unresolved"] == [
        {"scope": "kernel", "reason": f"Kernel {bad_id} could not be found"}
    ]


@pytest.mark.timeout(TEST_TIMEOUT)
async def test_kernel_handler(jp_fetch, jp_serverapp, pending_kernel_is_ready):
    # Create a kernel
    r = await jp_fetch(
        "api", "kernels", method="POST", body=json.dumps({"name": NATIVE_KERNEL_NAME})
    )
    kernel_id = json.loads(r.body.decode())["id"]
    r = await jp_fetch("api", "kernels", kernel_id, method="GET")
    kernel = json.loads(r.body.decode())
    assert r.code == 200
    assert isinstance(kernel, dict)
    assert "id" in kernel
    assert kernel["id"] == kernel_id

    # Requests a bad kernel id.
    bad_id = "111-111-111-111-111"
    with pytest.raises(tornado.httpclient.HTTPClientError) as e:
        await jp_fetch("api", "kernels", bad_id, method="GET")
    assert expected_http_error(e, 404)

    # Delete kernel with id.
    ready = await pending_kernel_is_ready(kernel_id)
    r = await jp_fetch(
        "api",
        "kernels",
        kernel_id,
        method="DELETE",
    )
    assert r.code == 204

    # Get list of kernels
    try:
        await pending_kernel_is_ready(kernel_id, ready)
    # If the kernel is already deleted, no need to await.
    except tornado.web.HTTPError:
        pass
    r = await jp_fetch("api", "kernels", method="GET")
    kernel_list = json.loads(r.body.decode())
    assert kernel_list == []

    # Request to delete a non-existent kernel id
    bad_id = "111-111-111-111-111"
    with pytest.raises(tornado.httpclient.HTTPClientError) as e:
        await jp_fetch("api", "kernels", bad_id, method="DELETE")
    assert expected_http_error(e, 404, "Kernel does not exist: " + bad_id)


@pytest.mark.timeout(TEST_TIMEOUT)
async def test_kernel_handler_startup_error(jp_fetch, jp_serverapp, jp_kernelspecs):
    if getattr(jp_serverapp.kernel_manager, "use_pending_kernels", False):
        return

    # Create a kernel
    with pytest.raises(HTTPClientError):
        await jp_fetch("api", "kernels", method="POST", body=json.dumps({"name": "bad"}))


@pytest.mark.timeout(TEST_TIMEOUT)
async def test_kernel_handler_startup_error_pending(
    jp_fetch, jp_ws_fetch, jp_serverapp, jp_kernelspecs
):
    if not getattr(jp_serverapp.kernel_manager, "use_pending_kernels", False):
        return

    jp_serverapp.kernel_manager.use_pending_kernels = True
    # Create a kernel
    r = await jp_fetch("api", "kernels", method="POST", body=json.dumps({"name": "bad"}))
    kid = json.loads(r.body.decode())["id"]

    with pytest.raises(HTTPClientError):
        await jp_ws_fetch("api", "kernels", kid, "channels")


@pytest.mark.flaky
@pytest.mark.timeout(TEST_TIMEOUT)
async def test_connection(jp_fetch, jp_ws_fetch, jp_http_port, jp_auth_header):
    # Create kernel
    r = await jp_fetch(
        "api", "kernels", method="POST", body=json.dumps({"name": NATIVE_KERNEL_NAME})
    )
    kid = json.loads(r.body.decode())["id"]

    # Get kernel info
    r = await jp_fetch("api", "kernels", kid, method="GET")
    model = json.loads(r.body.decode())
    assert model["connections"] == 0

    # Open a websocket connection.
    ws = await jp_ws_fetch("api", "kernels", kid, "channels")

    # Test that it was opened.
    r = await jp_fetch("api", "kernels", kid, method="GET")
    model = json.loads(r.body.decode())
    assert model["connections"] == 1

    # Close websocket
    ws.close()
    # give it some time to close on the other side:
    for _ in range(10):
        r = await jp_fetch("api", "kernels", kid, method="GET")
        model = json.loads(r.body.decode())
        if model["connections"] > 0:
            time.sleep(0.1)
        else:
            break

    r = await jp_fetch("api", "kernels", kid, method="GET")
    model = json.loads(r.body.decode())
    assert model["connections"] == 0


@pytest.mark.timeout(TEST_TIMEOUT)
async def test_interrupt_pending_kernel(
    jp_fetch, jp_serverapp, pending_kernel_is_ready, monkeypatch
):
    r = await jp_fetch(
        "api", "kernels", method="POST", body=json.dumps({"name": NATIVE_KERNEL_NAME})
    )
    kernel_id = json.loads(r.body.decode())["id"]
    await pending_kernel_is_ready(kernel_id)

    kernel = jp_serverapp.kernel_manager.get_kernel(kernel_id)
    pending_future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    monkeypatch.setattr(kernel, "_ready", pending_future)

    with pytest.raises(HTTPClientError) as e:
        await jp_fetch(
            "api",
            "kernels",
            kernel_id,
            "interrupt",
            method="POST",
            body=json.dumps({}),
        )
    assert expected_http_error(e, 409, "Kernel is in a pending state. Cannot interrupt.")
    pending_future.set_result(None)
