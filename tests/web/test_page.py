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
    subprocess.run([node, "--test", *sorted(Path("tests/web").glob("*.test.mjs"))], check=True)  # noqa: S603


def test_errand_example_leaves_the_required_field_empty() -> None:
    markup = (STATIC / "index.html").read_text()
    (field,) = re.findall(r'<input\b[^>]*\bid="errand"[^>]*>', markup)
    assert 'placeholder="Sort out dinner on the 30th."' in field
    assert re.search(r"\srequired\b", field)
    assert not re.search(r"\svalue\s*=", field)


def test_one_live_plate_starts_at_zero() -> None:
    markup = (STATIC / "index.html").read_text()
    (plate,) = re.findall(r'<p\b[^>]*class="plate"[^>]*>.*?</p>', markup, re.S)
    assert 'role="status"' in plate
    assert re.sub(r"<[^>]+>", "", plate) == "0 letters left the building"


def test_each_window_puts_flags_before_the_words_and_the_choice_before_slips_and_steps() -> None:
    windows = re.findall(r"<article\b.*?</article>", (STATIC / "index.html").read_text(), re.S)
    assert len(windows) == 3
    for window in windows:
        parts = [
            "<h2",
            'class="character"',
            "In this future",
            'class="change-count"',
            'class="flags"',
            'class="summary"',
            "Read it all",
            "Let this one happen",
            "What happens",
            'class="slips"',
            ">Steps<",
        ]
        assert [window.index(part) for part in parts] == sorted(window.index(part) for part in parts)
        (toggle,) = re.findall(r"<button\b[^>]*>Read it all</button>", window)
        assert 'type="button"' in toggle
        assert "hidden" in toggle
        assert "disabled" not in toggle
        assert "tabindex" not in toggle


def test_long_evidence_gets_the_full_paper_width_on_the_smallest_phones() -> None:
    css = (STATIC / "app.css").read_text()
    phone = css.split("@media (max-width: 375px)")[1]
    assert re.search(r"#evidence section\s*\{[^}]*grid-template-columns:\s*minmax\(0,\s*1fr\)", phone)
    assert re.search(r"\.inscription p\s*\{[^}]*min-width:\s*0", css)
    assert re.search(r"body\s*\{[^}]*overflow-wrap:\s*anywhere", css)


def test_hours_do_not_wrap_and_run_windows_can_scroll_to_the_top() -> None:
    css = (STATIC / "app.css").read_text()
    assert re.search(r"\.hours\s*\{[^}]*white-space:\s*nowrap", css)
    assert re.search(r"\.run-shown \.windows\s*\{[^}]*min-height:\s*100vh", css)


def test_arch_and_sill_frame_continuous_jambs_and_the_glow_sits_behind_all_windows() -> None:
    css = (STATIC / "app.css").read_text()
    markup = (STATIC / "index.html").read_text()
    assert 'id="spirit"' not in markup
    for window in re.findall(r"<article\b.*?</article>", markup, re.S):
        assert window.index("arch.webp") < window.index('class="pane"') < window.index("sill.webp")
    (jambs,) = re.findall(r"([^{}]+)\{[^{}]*jamb\.png[^{}]*repeat-y", css)
    (dimmed,) = re.findall(r"([^{}]+)\{[^{}]*filter:\s*brightness\(var\(--dim\)\)", css)
    frame = {part.strip() for part in dimmed.split(",")}
    assert {".arch > img:first-child", ".sill", ".roof"} <= frame
    for half in (".pane", ".tail"):
        assert half + "::before" in jambs
        assert half + "::before" in frame
    assert frame.isdisjoint({".arch", ".ghost", ".window", ".pane", ".tail", ".casement"})
    assert re.search(r"\.glow\s*\{[^}]*z-index:\s*-1", css)


def test_both_halves_contain_margins_and_only_missed_findings_can_be_clamped() -> None:
    css = (STATIC / "app.css").read_text()
    assert re.search(r"\.pane,\s*\.tail\s*\{[^}]*display:\s*flow-root", css)
    assert re.search(r"\.matched\s*\{[^}]*white-space:\s*nowrap", css)
    clamps = re.findall(r"([^{}]+)\{[^{}]*line-clamp:", css)
    assert all(".mismatch" in selector and "span:not" not in selector for selector in clamps)
    assert re.search(r"#again\s*\{[^}]*display:\s*block;[^}]*margin-inline:\s*auto", css)


def test_letter_tombstone_and_comparison_copy_and_controls() -> None:
    markup = (STATIC / "index.html").read_text()
    copy = source() + (STATIC.parent / "views.py").read_text()
    assert re.search(r'<details id="visitor">\s*<summary>Slip a letter into the inbox</summary>', markup)
    assert markup.index('id="errand"') < markup.index("<textarea") < markup.index('class="windows"')
    privacy = "The ghosts will read it like any other letter. It belongs to this run only and reaches no real inbox."
    assert f'<p id="privacy">{privacy}</p>' in markup
    assert 'aria-describedby="privacy letter-warning letter-count"' in markup
    assert 'id="letter-warning">A ghost can still quote or paraphrase it in mail you choose to send.' in markup
    for line in (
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
    assert re.search(r'<template id="grave">.*?class="stone".*?class="inscription".*?</template>', markup, re.S)
    assert re.search(r"border-image:.*tombstone.webp.*300 57 190 57 fill", source())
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


def test_house_art_and_evening_picture_budget() -> None:
    markup = (STATIC / "index.html").read_text()
    css = (STATIC / "app.css").read_text()
    used = set(re.findall(r"/static/house/([\w.-]+)", source()))
    assert used == {path.name for path in (STATIC / "house").iterdir()}
    for image in re.findall(r"<img\b[^>]+>", markup):
        assert 'width="' in image
        assert 'height="' in image
    # Only these selectors can defer an image beyond the first evening paint.
    deferred = {
        "dawn-west.webp": r"happening.*morning",
        "dawn-east.webp": r"happening.*morning",
        "shutters.webp": r"\.shut\b",
        "letter.webp": r"\.flying\b",
        "tombstone.webp": r"\.stone\b",
        "slips.svg": r"\.slip\b",
    }
    for file, guard in deferred.items():
        assert file not in markup
        selectors = re.findall(r"([^{}]+)\{[^{}]*" + re.escape(file), css)
        assert selectors
        assert all(re.search(guard, s) for s in selectors)
    street = css.split("@media (min-width: 700px)")[1].split("\n}")[0]
    for image in ("night-west.webp", "night-east.webp", "dawn-west.webp", "dawn-east.webp", "moon.webp"):
        assert image in street
        assert css.count(image) == 1
    total = sum((STATIC / "house" / name).stat().st_size for name in used - deferred.keys())
    assert total + (STATIC / "icon.svg").stat().st_size <= 1_000_000


def test_motion_only_composites_transforms_and_opacity() -> None:
    css = (STATIC / "app.css").read_text()
    rules = re.findall(r"@keyframes\s+[\w-]+\s*\{((?:[^{}]|\{[^{}]*\})*)\}", css)
    assert rules
    for rule in rules:
        assert set(re.findall(r"([\w-]+)\s*:", rule)) <= {"transform", "opacity"}
    for transition in re.findall(r"\btransition:\s*([^;}]+)", css):
        assert all(
            re.match(r"\s*(?:transform|opacity|none)\b", item) for item in re.split(r",(?![^()]*\))", transition)
        )
    assert "prefers-reduced-motion: reduce" in css
    assert "animation: none !important" in css
    assert "transition: none !important" in css
