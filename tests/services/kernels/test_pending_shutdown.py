"""Shutting down a pending kernel must not cancel the kernel manager's ``ready`` future.

See https://github.com/jupyter-server/jupyter_server/issues/1743
"""

import asyncio
import json
import os
import typing as t

import pytest
from jupyter_client.kernelspec import NATIVE_KERNEL_NAME
from traitlets import Instance

from jupyter_server.services.kernels.kernelmanager import ServerKernelManager

pytestmark = pytest.mark.skipif(
    os.name == "nt", reason="Pending kernels are broken on Windows, see jupyter_server#672"
)


class GatedStartKernelManager(ServerKernelManager):
    """Keeps the kernel pending until the test sets its ``start_gate``."""

    start_gate = Instance(asyncio.Event, args=())

    async def _async_launch_kernel(self, kernel_cmd: list[str], **kw: t.Any) -> None:
        await super()._async_launch_kernel(kernel_cmd, **kw)
        await self.start_gate.wait()


@pytest.fixture
def jp_server_config() -> dict[str, t.Any]:
    return {
        "ServerApp": {
            "kernel_manager_class": "jupyter_server.services.kernels.kernelmanager.AsyncMappingKernelManager"
        },
        "AsyncMappingKernelManager": {
            "use_pending_kernels": True,
            "kernel_manager_class": "tests.services.kernels.test_pending_shutdown.GatedStartKernelManager",
        },
        "KernelManager": {"shutdown_wait_time": 0},
    }


@pytest.mark.timeout(60)
@pytest.mark.parametrize("trigger", ["delete_kernel", "change_session_kernel"])
async def test_shutdown_pending_kernel_keeps_ready(
    trigger: str,
    jp_fetch: t.Any,
    jp_serverapp: t.Any,
    jp_root_dir: t.Any,
) -> None:
    mkm = jp_serverapp.kernel_manager
    try:
        # Setup: start a kernel, which the gate keeps in the pending state.
        if trigger == "delete_kernel":
            r = await jp_fetch("api", "kernels", method="POST", body="{}")
            kernel_id = json.loads(r.body.decode())["id"]
        else:
            jp_root_dir.joinpath("nb.ipynb").write_text("{}", encoding="utf-8")
            body = {"path": "nb.ipynb", "type": "notebook", "kernel": {"name": NATIVE_KERNEL_NAME}}
            r = await jp_fetch("api", "sessions", method="POST", body=json.dumps(body))
            session = json.loads(r.body.decode())
            kernel_id = session["kernel"]["id"]

        ready = mkm.get_kernel(kernel_id).ready
        assert not ready.done(), "kernel must still be starting when shutdown is requested"

        # Trigger: shut the pending kernel down, either directly or by switching the session to a new kernel.
        if trigger == "delete_kernel":
            shutdown = jp_fetch("api", "kernels", kernel_id, method="DELETE")
        else:
            body = {"kernel": {"name": NATIVE_KERNEL_NAME}}
            shutdown = jp_fetch(
                "api", "sessions", session["id"], method="PATCH", body=json.dumps(body)
            )
        # The request may block until the start finishes, so run it alongside the assertions.
        request = asyncio.ensure_future(shutdown)
        # The server cancels its waiter task and drops it from _pending_kernel_tasks in the same step.
        while kernel_id in mkm._pending_kernel_tasks:
            assert not request.done(), request.exception()
            await asyncio.sleep(0.01)

        # Assert: cancelling the waiter task must leave the kernel's own ready future alone.
        assert not ready.cancelled()
    finally:
        # The session case also starts a replacement kernel, which teardown would wait on forever.
        for kid in mkm.list_kernel_ids():
            mkm.get_kernel(kid).start_gate.set()

    # Cleanup: once released, the start finishes and the shutdown removes the old kernel.
    await request
    for _ in range(100):
        r = await jp_fetch("api", "kernels", method="GET")
        if kernel_id not in [k["id"] for k in json.loads(r.body.decode())]:
            break
        await asyncio.sleep(0.1)
    else:
        pytest.fail(f"kernel {kernel_id} was never removed")
