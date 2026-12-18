import asyncio

import pytest


@pytest.fixture()
def jp_server_config(jp_server_config):
    return {
        "ServerApp": {
            "kernel_manager_class": "tests.services.sessions.test_api.NewPortsMappingKernelManager"
        },
        "MappingKernelManager": {"kernel_info_timeout": 5},
    }


async def test_restart_with_new_ports_resolves(jp_serverapp):
    """The future returned by a restart that changes ports must resolve; it
    used to hang because re-watching activity ran the restart's own cleanup."""
    km = jp_serverapp.kernel_manager
    kernel_id = await km.start_kernel()
    await asyncio.sleep(1)  # let the activity stream start
    ports = list(km.get_kernel(kernel_id).ports)
    future = await km.restart_kernel(kernel_id)
    assert km.get_kernel(kernel_id).ports != ports
    await asyncio.wait_for(future, 4)
    await km.shutdown_kernel(kernel_id, now=True)
