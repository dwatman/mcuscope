"""A download is saved under its session's name on every OS (SPEC 3.4 exports)."""

from __future__ import annotations

import pytest

from mcuscope.server import _safe_download_stem


@pytest.mark.parametrize("name", ["con.txt", "NUL.tar.gz", "com1.log", "aux"])
def test_a_windows_device_name_with_an_extension_is_still_a_device(name) -> None:
    """Windows opens the console, or nothing, for `con.txt`, so the download is lost."""
    assert _safe_download_stem(name) == "_" + name


def test_a_name_that_only_starts_like_a_device_is_kept() -> None:
    assert _safe_download_stem("console.log") == "console.log"
