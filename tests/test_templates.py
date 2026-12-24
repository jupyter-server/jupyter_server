"""Test that the server's own pages work with a strict Content-Security-Policy"""

from html.parser import HTMLParser

import pytest


class PageCodeFinder(HTMLParser):
    """Minimal HTML parser to find inline code and the files that a page loads"""

    def __init__(self):
        super().__init__()
        self.inline = []
        self.files = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "script" and "src" in attrs:
            self.files.append(attrs["src"])
        elif tag == "link" and attrs.get("rel") == "stylesheet":
            self.files.append(attrs["href"])
        elif tag in ("script", "style"):
            self.inline.append(self.get_starttag_text())
        if "style" in attrs or any(name.startswith("on") for name in attrs):
            self.inline.append(self.get_starttag_text())


@pytest.mark.parametrize(
    "path, code, static_file",
    [
        ("/", 200, "js/remove-token-from-url.js"),
        ("login", 200, "js/remove-token-from-url.js"),
        ("logout", 200, "js/remove-token-from-url.js"),
        ("nosuchpage", 404, "js/remove-token-from-url.js"),
        ("nosuchpage", 404, "style/error-page.css"),
        ("view/test.html", 200, "style/view-page.css"),
    ],
)
async def test_page_has_no_inline_code(
    jp_fetch, http_server_client, jp_base_url, jp_root_dir, path, code, static_file
):
    """A policy like "default-src 'self'" blocks inline scripts and styles"""
    jp_root_dir.joinpath("test.html").write_text("test")
    # the login page is only shown to users who are not logged in
    headers = {"Authorization": ""} if path == "login" else {}
    r = await jp_fetch(path, headers=headers, raise_error=False)
    assert r.code == code
    page = PageCodeFinder()
    page.feed(r.body.decode())
    assert page.inline == []

    urls = [url for url in page.files if url.startswith(f"{jp_base_url}static/{static_file}?v=")]
    assert len(urls) == 1
    # fetch the file without logging in, as the login page does
    r = await http_server_client.fetch(urls[0])
    assert r.code == 200
    assert r.headers["Content-Type"] in ("application/javascript", "text/css")
