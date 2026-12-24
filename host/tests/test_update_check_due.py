"""The release check asks once a day, across restarts too (SPEC 3.6)."""

from __future__ import annotations

import json
import time

import pytest

from mcuscope import update_check as uc
from tests.test_update_check import checker


@pytest.mark.parametrize("hours, due", [(1, False), (23, False), (25, True)])
def test_a_check_is_due_a_day_after_the_last_one(tmp_path, monkeypatch, hours, due) -> None:
    monkeypatch.delenv(uc.ENV_ENABLE, raising=False)
    cache = {"latest": "9.9.9", "checked_at": time.time() - hours * 3600}
    (tmp_path / "update.json").write_text(json.dumps(cache), encoding="utf-8")
    assert checker(tmp_path)._due() is due
