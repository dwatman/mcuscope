"""`mcu ai-guide [TOPIC]...`: page size, the topic list, and picking pages (SPEC 6)."""

from __future__ import annotations

import json
import re

import pytest

from mcuscope import ai_guide, cli
from tests.support import UNREACHABLE


def test_every_page_fits_in_one_tool_result() -> None:
    sizes = {name: len(page) for name, page in {"start": ai_guide.START, **ai_guide.TOPICS}.items()}
    assert all(n <= ai_guide.PAGE_MAX for n in sizes.values()), sizes


def test_the_start_page_lists_every_topic_in_order() -> None:
    listed = re.findall(r"^  ([a-z]+) {2,}\S", ai_guide.START.split("TOPICS:")[1].split("RULES")[0],
                        flags=re.M)
    assert listed == [*ai_guide.TOPICS, "all"]
    assert all(page.startswith(f"{name.upper()}:") for name, page in ai_guide.TOPICS.items())


def test_a_page_another_page_points_to_exists() -> None:
    named = set(re.findall(r"\(?see (?:the script in )?`([a-z]+)`", ai_guide.AI_GUIDE))
    assert named and named <= set(ai_guide.TOPICS), named


@pytest.mark.parametrize(("argv", "want"), [
    ([], ai_guide.START),
    (["can"], ai_guide.TOPICS["can"]),
    (["CAN", "can"], ai_guide.TOPICS["can"]),
    (["i2c"], ai_guide.TOPICS["cmd"]),
    (["flash", "plot"], ai_guide.TOPICS["flash"] + "\n" + ai_guide.TOPICS["plot"]),
    (["all"], ai_guide.AI_GUIDE),
])
def test_the_pages_asked_for_are_printed(capsys, argv, want) -> None:
    assert cli.main(["ai-guide", *argv, *UNREACHABLE]) == 0
    assert capsys.readouterr().out == want + "\n"


def test_an_alias_names_a_topic() -> None:
    assert {a for a in ai_guide._ALSO.values() if a} <= set(ai_guide.TOPICS)
    assert not set(ai_guide._ALSO) & set(ai_guide.TOPICS)


def test_an_unknown_topic_is_refused_with_the_list(capsys) -> None:
    assert cli.main(["--json", "ai-guide", "uart", *UNREACHABLE]) == 1
    obj = json.loads(capsys.readouterr().out)
    assert obj["kind"] == "usage" and "no such topic: uart" in obj["error"]
    assert all(t in obj["error"] for t in ai_guide.TOPICS)
