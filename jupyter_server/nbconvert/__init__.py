"""Shared exporter discovery for the nbconvert handlers."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from functools import partial

# Exporter lookup can read templates from disk and is not thread-safe (see #545).
# Serialize lookup and construction, even if the awaiting request is cancelled.
# The actual conversions still run in parallel.
_exporter_executor = ThreadPoolExecutor(max_workers=1)


async def _run_exporter_lookup(func, *args, **kwargs):
    """Run an exporter lookup off the event loop with the caller's context."""
    loop = asyncio.get_running_loop()
    lookup = partial(func, *args, **kwargs)
    return await loop.run_in_executor(_exporter_executor, copy_context().run, lookup)
