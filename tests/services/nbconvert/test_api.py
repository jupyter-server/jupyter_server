import asyncio
import json
import threading

import pytest

pytest.importorskip("nbconvert")

from nbconvert.exporters.python import PythonExporter
from nbformat import writes
from nbformat.v4 import new_notebook


async def test_list_formats(jp_fetch):
    r = await jp_fetch("api", "nbconvert", method="GET")
    formats = json.loads(r.body.decode())
    # Verify the type of the response.
    assert isinstance(formats, dict)
    # Verify that all returned formats have an
    # output mimetype defined.
    required_keys_present = []
    for _, data in formats.items():
        required_keys_present.append("output_mimetype" in data)
    assert all(required_keys_present), "All returned formats must have a `output_mimetype` key."


async def test_serial_exporter_initialization_off_event_loop(jp_fetch, jp_root_dir, monkeypatch):
    # Discovering exporters and loading templates can involve slow filesystem access.
    notebook = new_notebook()
    (jp_root_dir / "test.ipynb").write_text(writes(notebook), encoding="utf-8")
    threads = set()
    original_init = PythonExporter.__init__

    def record_init(self, *args, **kwargs):
        threads.add(threading.current_thread())
        original_init(self, *args, **kwargs)

    monkeypatch.setattr(PythonExporter, "__init__", record_init)
    responses = await asyncio.gather(
        jp_fetch("api", "nbconvert"),
        jp_fetch("nbconvert", "python", "test.ipynb"),
        jp_fetch("nbconvert", "python", method="POST", body=json.dumps({"content": notebook})),
    )
    assert all(response.code == 200 for response in responses)
    # Listing and converting must serialize exporter initialization off the event loop.
    assert len(threads) == 1
    assert threading.current_thread() not in threads
