"""Behaviour of the nbconvert endpoints when nbconvert is not installed."""

import json
import sys

import pytest
from nbformat import writes
from nbformat.v4 import new_notebook
from tornado.httpclient import HTTPClientError


def uninstall(monkeypatch, missing):
    """Make importing `missing` fail as if it was not installed."""

    class Finder:
        def find_spec(self, name, path=None, target=None):
            if name == missing:
                raise ModuleNotFoundError(f"No module named {name!r}", name=name)

    for name in list(sys.modules):
        if name.split(".")[0] in {"nbconvert", missing}:
            monkeypatch.delitem(sys.modules, name)
    monkeypatch.setattr(sys, "meta_path", [Finder(), *sys.meta_path])


@pytest.fixture
def no_nbconvert(monkeypatch):
    uninstall(monkeypatch, "nbconvert")


async def test_list_formats_without_nbconvert(jp_fetch, no_nbconvert):
    r = await jp_fetch("api", "nbconvert", method="GET")
    assert r.code == 200
    assert json.loads(r.body.decode()) == {}


async def test_export_without_nbconvert(jp_fetch, jp_root_dir, no_nbconvert):
    (jp_root_dir / "a.ipynb").write_text(writes(new_notebook()), encoding="utf-8")
    with pytest.raises(HTTPClientError) as e:
        await jp_fetch("nbconvert", "html", "a.ipynb", method="GET")
    assert e.value.code == 501
    assert b"pip install nbconvert" in e.value.response.body


@pytest.fixture
def broken_nbconvert(monkeypatch):
    pytest.importorskip("nbconvert")
    uninstall(monkeypatch, "mistune")


@pytest.mark.parametrize("url", [("api", "nbconvert"), ("nbconvert", "html", "a.ipynb")])
async def test_broken_nbconvert_is_an_error(jp_fetch, broken_nbconvert, url):
    with pytest.raises(HTTPClientError) as e:
        await jp_fetch(*url, method="GET")
    assert e.value.code == 500
    assert b"Could not import nbconvert" in e.value.response.body
