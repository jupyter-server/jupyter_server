"""Restarting a kernel on changed ports must not close the new restart channel.

See https://github.com/jupyter-server/jupyter_server/issues/1785
"""

import asyncio
from unittest.mock import MagicMock

from jupyter_server.services.kernels.kernelmanager import AsyncMappingKernelManager


async def test_restart_kernel_changed_ports_keeps_channel_and_resolves() -> None:
    mkm = AsyncMappingKernelManager(kernel_info_timeout=0.1)
    kernel_id = "11111111-1111-1111-1111-111111111111"
    kernel = MagicMock()
    kernel.ports = [50001, 50002, 50003, 50004, 50005]
    kernel.execution_state = "idle"
    kernel._activity_stream = None
    kernel._pending_restart_cleanup = None
    kernel.session = MagicMock(config=None, key=b"secret")

    closed = [False]
    shell_channel = MagicMock()
    shell_channel.closed.side_effect = lambda: closed[0]
    shell_channel.close.side_effect = lambda: closed.__setitem__(0, True)
    kernel.connect_shell.return_value = shell_channel
    kernel.connect_iopub.return_value = MagicMock()

    async def restart_kernel(now=False):
        kernel.ports = [60001, 60002, 60003, 60004, 60005]

    kernel.restart_kernel = restart_kernel
    kernel.ready = asyncio.Future()
    kernel.ready.set_result(None)
    mkm._kernels[kernel_id] = kernel
    mkm._kernel_ports[kernel_id] = [50001, 50002, 50003, 50004, 50005]

    future = await mkm._async_restart_kernel(kernel_id)

    # The new channel must stay open, and the state must be recorded on the kernel.
    assert not shell_channel.closed()
    assert kernel.execution_state == "starting"

    # A reply on the new channel resolves the future and closes the channel.
    reply = {"header": {"msg_type": "kernel_info_reply"}}
    on_reply = shell_channel.on_recv.call_args.args[0]
    on_reply(reply)
    assert await asyncio.wait_for(future, timeout=1) == reply
    assert shell_channel.closed()
