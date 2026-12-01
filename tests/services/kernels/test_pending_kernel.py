"""Regression tests for shutting down a kernel that is still starting."""

import asyncio

import pytest

from jupyter_server.prometheus.metrics import KERNEL_CURRENTLY_RUNNING_TOTAL
from jupyter_server.services.kernels.kernelmanager import AsyncMappingKernelManager


class FakeKernel:
    """Kernel manager stand-in whose ``ready`` future the test controls."""

    def __init__(self, ready):
        self.ready = ready
        self.kernel_name = "python3"
        self.kernel_id = "kernel-id"
        self.ports = [1, 2, 3, 4, 5]
        self.shutdown_calls = []
        self.restart_callbacks = []

    def add_restart_callback(self, callback, event="restart"):
        self.restart_callbacks.append((callback, event))

    async def shutdown_kernel(self, now=False, restart=False):
        self.shutdown_calls.append((now, restart))


@pytest.fixture
def kernel_manager(tmp_path):
    manager = AsyncMappingKernelManager(
        use_pending_kernels=True,
        root_dir=str(tmp_path),
    )
    yield manager
    context = getattr(manager, "context", None)
    if context is not None and not context.closed:
        context.destroy(linger=0)


async def _await_ready(ready):
    """Await a kernel ``ready`` future the way a channels handler does."""
    await ready


async def _wait_until_parked(task, *, label):
    """Wait until ``task`` is suspended on a future.

    Cancelling a task only cancels the future it is currently awaiting, so
    the regression test has to cancel from that state.
    """
    for _ in range(100):
        if getattr(task, "_fut_waiter", None) is not None:
            return
        if task.done():
            break
        await asyncio.sleep(0)
    raise AssertionError(f"{label} did not park on a future")


def _track_activity(manager):
    watched = []
    manager.start_watching_activity = watched.append
    return watched


async def test_finish_kernel_start_completes_when_ready(kernel_manager):
    """A normal pending start still records ports once ``ready`` resolves."""
    kernel_id = "kernel-id"
    ready = asyncio.get_running_loop().create_future()
    kernel = FakeKernel(ready)
    watched = _track_activity(kernel_manager)
    kernel_manager._kernels[kernel_id] = kernel

    task = asyncio.create_task(kernel_manager._finish_kernel_start(kernel_id))
    await _wait_until_parked(task, label="start waiter")
    ready.set_result(None)
    await task

    assert kernel_manager._kernel_ports[kernel_id] == kernel.ports
    assert watched == [kernel_id]
    assert [event for _callback, event in kernel.restart_callbacks] == ["dead"]


async def test_shutdown_pending_kernel_does_not_cancel_ready(kernel_manager):
    """Cancel the pending start waiter without cancelling ``KernelManager.ready``.

    With pending kernels, shutting down a kernel that has not finished
    starting cancels ``_finish_kernel_start``. That waiter awaits
    ``km.ready``. Cancelling it must not cancel ``ready`` itself: the
    start can still succeed, every other awaiter must see that result,
    and shutdown must still stop the kernel afterwards.
    """
    kernel_id = "pending-kernel"
    loop = asyncio.get_running_loop()
    ready = loop.create_future()
    kernel = FakeKernel(ready)
    release_start = asyncio.Event()
    watched = _track_activity(kernel_manager)
    kernel_manager._kernels[kernel_id] = kernel
    kernel_manager._kernel_connections[kernel_id] = 0
    # ``shutdown_kernel`` decrements the running-kernel gauge.
    KERNEL_CURRENTLY_RUNNING_TOTAL.labels(type=kernel.kernel_name).inc()

    async def complete_start():
        await release_start.wait()
        # What ``jupyter_client`` does after a launch that actually succeeded.
        ready.set_result(None)

    start_task = asyncio.create_task(complete_start())
    kernel_manager._pending_kernels[kernel_id] = start_task
    finish_task = asyncio.create_task(kernel_manager._finish_kernel_start(kernel_id))
    kernel_manager._pending_kernel_tasks[kernel_id] = finish_task
    # Stands in for ZMQChannelsHandler.prepare(), which awaits ``ready`` too.
    consumer = asyncio.create_task(_await_ready(ready))
    shutdown_task = None

    try:
        await _wait_until_parked(finish_task, label="start waiter")
        await _wait_until_parked(consumer, label="ready consumer")

        shutdown_task = asyncio.create_task(kernel_manager.shutdown_kernel(kernel_id))
        for _ in range(100):
            if kernel_id not in kernel_manager._pending_kernel_tasks and not shutdown_task.done():
                await asyncio.sleep(0)
                break
            if shutdown_task.done():
                break
            await asyncio.sleep(0)
        else:
            raise AssertionError("shutdown did not cancel the pending start waiter")

        assert ready.cancelled() is False
        assert finish_task.cancelled() is True

        release_start.set()
        await shutdown_task
        removal = kernel_manager._pending_kernels.get(kernel_id)
        if removal is not None:
            await removal

        assert ready.done() is True
        assert ready.cancelled() is False
        assert ready.result() is None
        await consumer
        assert watched == []
        assert kernel.restart_callbacks == []
        assert kernel.shutdown_calls == [(False, False)]
        assert kernel_id not in kernel_manager
    finally:
        release_start.set()
        pending = [
            task
            for task in (shutdown_task, start_task, finish_task, consumer)
            if task is not None and not task.done()
        ]
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
