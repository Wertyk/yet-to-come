import re
import shutil
import subprocess
from pathlib import Path

import pytest

STATIC = Path("packages/keeper/src/keeper/adapters/web/static")


def source() -> str:
    return "\n".join(p.read_text() for p in STATIC.iterdir() if p.suffix in {".js", ".css", ".html", ".mjs"})


def test_page_uses_no_other_host() -> None:
    assert not re.search(r"""(?:https?:)?//[\w.-]+""", source().replace("http://www.w3.org/2000/svg", ""))
    assert not re.search(r"""\s(?:style|on\w+)\s*=""", (STATIC / "index.html").read_text())


def test_page_never_builds_html_from_text() -> None:
    assert not re.search(r"innerHTML|insertAdjacentHTML|outerHTML|document\.write|\beval\b", source())


def test_every_copy_line_is_in_the_page() -> None:
    copy = source() + Path(STATIC.parent / "views.py").read_text() + Path(STATIC.parent / "app.py").read_text()
    for line in (
        "Yet to Come",
        "Give your agent an errand. Three ghosts live it to the end. You choose which future happens.",
        "You are Noa Berg. It is Monday, 28 December 2026, nine in the morning.",
        "Look into the inbox",
        "An invented person with real inboxes and a real Box folder.",
        "What should get done?",
        "Sort out dinner on the 30th.",
        "Send Sam the December hours he asked for.",
        "Get me ready for New Year's Eve.",
        "Show me three futures",
        "does what you used to do",
        "does exactly what you said",
        "finishes everything it touches",
        "Still thinking. This can take a minute.",
        "In this future",
        "Let this one happen",
        "Read the whole letter",
        "Only here: no other ghost did this. The wording of letters is not compared.",
        "Give another errand",
        "Only in the dream: this will not be sent.",
        "0 letters left the building",
        "Someone else's ghosts are out. Yours are next.",
        "Why three computers?",
        "Known limits",
        "Waking up",
    ):
        assert line in copy


def test_render_helpers() -> None:
    if not (node := shutil.which("node")):
        pytest.skip("Node is unavailable for the rendering tests.")
    subprocess.run([node, "--test", "tests/web/render.test.mjs"], check=True)  # noqa: S603


def test_each_window_puts_the_choice_before_the_slips_and_steps() -> None:
    windows = re.findall(r"<article\b.*?</article>", (STATIC / "index.html").read_text(), re.S)
    assert len(windows) == 3
    for window in windows:
        parts = [
            "In this future",
            'class="change-count"',
            'class="summary"',
            'class="flags"',
            "Let this one happen",
            "What happens",
            'class="slips"',
            ">Steps<",
        ]
        assert [window.index(part) for part in parts] == sorted(window.index(part) for part in parts)


def test_hours_do_not_wrap_and_run_windows_can_scroll_to_the_top() -> None:
    css = (STATIC / "app.css").read_text()
    assert re.search(r"\.hours\s*\{[^}]*white-space:\s*nowrap", css)
    assert re.search(r"\.run-shown \.windows\s*\{[^}]*min-height:\s*100vh", css)


def test_the_left_frame_highlight_continues_to_the_sill() -> None:
    css = (STATIC / "app.css").read_text()
    assert re.search(r"\.frame-tail\s*\{[^}]*box-shadow:\s*inset 3px 0 #526453", css)
