from string import ascii_lowercase

import pytest

from jupyter_server.i18n import (
    TRANSLATIONS_CACHE,
    cached_load,
    combine_translations,
    parse_accept_lang_header,
)


@pytest.mark.parametrize(
    "accept_language,expected",
    [
        # most preferred language last
        ("en-US,en;q=0.9,zh-CN;q=0.8", ["zh_CN", "en", "en_US"]),
        ("zh-CN;q=0.001", ["zh_CN"]),
        ("en ; q = 0.8", ["en"]),
        # q=0 means "not acceptable"
        ("zh-CN;q=0,en", ["en"]),
        # a weight that is not a q value is ignored, not a reason to raise
        ("en;q=0x1", ["en"]),
        ("en;q=1a1", ["en"]),
        ("en;q=0 5", ["en"]),
        ("", []),
    ],
)
def test_parse_accept_lang_header(accept_language, expected):
    assert parse_accept_lang_header(accept_language) == expected


def test_cached_load_ignores_unknown_language():
    before = dict(TRANSLATIONS_CACHE["nbjs"])
    assert cached_load("notalang") == {}
    assert TRANSLATIONS_CACHE["nbjs"] == before


def test_combine_translations_ignores_unknown_languages():
    before = dict(TRANSLATIONS_CACHE["nbjs"])
    # 676 distinct language codes the regex accepts, none of them installed
    header = ",".join(f"q{a}{b}" for a in ascii_lowercase for b in ascii_lowercase)
    combined = combine_translations(header)
    assert combined["locale_data"]["nbjs"] == {"": {"domain": "nbjs"}}
    assert TRANSLATIONS_CACHE["nbjs"] == before


def test_combine_translations_reads_installed_language():
    combined = combine_translations("zh-CN")
    assert combined["domain"] == "nbjs"
    assert "zh_CN" in TRANSLATIONS_CACHE["nbjs"]
