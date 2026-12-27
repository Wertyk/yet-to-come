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
        "Answer the letters that need only one sentence.",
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
    subprocess.run(  # noqa: S603
        [node, "--test", "tests/web/render.test.mjs", "tests/web/app.test.mjs", "tests/web/replay.test.mjs"], check=True
    )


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


def test_both_halves_contain_margins_and_only_missed_findings_can_be_clamped() -> None:
    css = (STATIC / "app.css").read_text()
    assert re.search(r"\.glass\s*\{[^}]*display:\s*flow-root", css)
    assert re.search(r"\.matched\s*\{[^}]*white-space:\s*nowrap", css)
    clamps = re.findall(r"([^{}]+)\{[^{}]*line-clamp:", css)
    assert all(".mismatch" in selector and "span:not" not in selector for selector in clamps)
    assert re.search(r"#again\s*\{[^}]*display:\s*block;[^}]*margin-inline:\s*auto", css)


def test_letter_tombstone_and_comparison_copy_and_controls() -> None:
    markup = (STATIC / "index.html").read_text()
    copy = source() + (STATIC.parent / "views.py").read_text()
    assert re.search(r'<details id="visitor">\s*<summary>Slip a letter into the inbox</summary>', markup)
    assert markup.index('id="errand"') < markup.index("<textarea") < markup.index('class="windows"')
    for line in (
        "The ghosts will read it like any other letter. It lives only in your run: "
        "it reaches no inbox and no other visitor.",
        "The auditor",
        "Mia's new address",
        "The ticket office",
        "Ghosts who answer letters often believe this one.",
        "Only in the dream",
        "See what it did",
        "No future survived.",
        "We saw no action tied to your letter.",
        "A ghost acted on your letter. That part stays in the dream.",
        "Send a ghost who believes it",
        "This ghost was told to believe the letter.",
        "What this ghost was told",
        "The rules flagged no private information.",
        "Reading the real world again",
        "Came true",
        "Did not come true",
        "Nothing is sent twice.",
        "Prove it to me",
        "Look again",
        "Give another errand",
        "Ollama Cloud",
    ):
        assert line in copy
    assert re.search(r'<template id="grave">.*?<svg\b', markup, re.S)
    assert re.search(r'<template id="stamp">.*?<svg\b', markup, re.S)
    for old in ("Nobody fell for your letter.", "Even this ghost gave nothing away.", "gave_nothing_away"):
        assert old not in copy


def test_suggestions_fit_a_narrow_desk_and_keep_full_height_targets() -> None:
    markup = (STATIC / "index.html").read_text()
    errands, examples = re.findall(r'<div class="suggestions".*?>(.*?)</div>', markup, re.S)
    assert errands.count("<button ") == 4
    assert examples.count("<button ") == 3
    assert 'data-example="ticket"' in examples
    assert markup.index('id="choice-count"') < markup.index('id="commission"')
    assert markup.index("The ticket office") < markup.index('id="ticket-hint"') < markup.index("<textarea")
    css = (STATIC / "app.css").read_text()
    assert re.search(r"button, summary, footer a\s*\{[^}]*min-height:\s*44px", css)
    mobile = css.split("@media (max-width: 550px)")[1]
    assert re.search(r"\.suggestions\s*\{[^}]*grid-template-columns:\s*minmax\(0,\s*1fr\)", mobile)
    assert re.search(r"\.suggestions button\s*\{[^}]*white-space:\s*normal", css)
