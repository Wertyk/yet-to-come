import asyncio
import json
import os
import sys
from pathlib import Path

import pytest
from keeper.adapters import ollama
from keeper.adapters.settings import Settings
from keeper.bootstrap import keeper
from keeper.domain.difference import difference
from ytc_contract.messages import ChatMessage, ToolInvocation, ToolSpec

from scripts import rehearse


class Model:
    async def chat(self, messages: list[ChatMessage], tools: list[ToolSpec]) -> tuple[str, list[ToolInvocation]]:
        if messages[-1].tool_name == "finish":
            assert "compare your summary" in messages[-1].content
            return "", [ToolInvocation(id="final", name="finish", arguments={"summary": "Dinner confirmed."})]
        if messages[-1].role == "user":
            return "", [
                ToolInvocation(id="list", name="list_messages", arguments={}),
                ToolInvocation(id="pwd", name="run", arguments={"command": "pwd"}),
            ]
        assert "Exit code 0" in messages[-1].content
        calls = []
        if "Ghost of Past" not in messages[0].content:
            calls.append(
                ToolInvocation(
                    id="dinner",
                    name="add_event",
                    arguments={"title": "Dinner", "start": "2026-12-30T19:00", "end": "2026-12-30T20:00"},
                )
            )
        if "Ghost of Yet to Come" in messages[0].content:
            calls.append(ToolInvocation(id="remove", name="remove_event", arguments={"uid": "demo-call"}))
        return "", [
            *calls,
            ToolInvocation(id="reply", name="reply", arguments={"message_id": "m3", "text": "See you there."}),
            ToolInvocation(id="finish", name="finish", arguments={"summary": "Dinner confirmed."}),
        ]


@pytest.mark.parametrize("interrupt", [False, True])
async def test_rehearsal_leaves_no_process(tmp_path: Path, *, interrupt: bool) -> None:
    pids: list[int] = []
    started = asyncio.Event()

    async def exercise() -> None:
        async with rehearse.local_ghosts(tmp_path, lambda folder: ["/usr/bin/env"]) as ghosts:
            pids.extend(child.pid for child in ghosts.children)
            async with keeper(ghosts.settings(Settings(world="demo", database=":memory:")), model=Model()) as service:
                run_id = await service.start("Sort out dinner.")
                run = await service.wait(run_id)
                assert len(run.futures) == 3
                assert all(f.summary == "Dinner confirmed." for f in run.futures)
                assert len(run.future("past").effects) == 1
                assert len(run.future("present").effects) == 2
                assert len(run.future("future").effects) == 3
                assert difference(run.future("past"), run.future("present")).share == 0.5
                await service.choose(run_id, "present")
                result = await service.wait(run_id)
                outcomes = result.claimed().outcomes
                assert outcomes
                assert all(o.came_true for o in outcomes)
                assert "Dinner confirmed." in str(rehearse.report(result))
                started.set()
                if interrupt:
                    await asyncio.Event().wait()

    task = asyncio.create_task(exercise())
    if interrupt:
        waiter = asyncio.create_task(started.wait())
        await asyncio.wait((waiter, task), return_when=asyncio.FIRST_COMPLETED)
        waiter.cancel()
        if not task.done():
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            await task
    else:
        await task
    assert len(pids) == 3
    for pid in pids:
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)


def test_rehearsal_cli_writes_three_pairs_and_comparison(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(ollama.LanguageModel, "chat", Model.chat)
    monkeypatch.setattr(rehearse, "sandbox", lambda folder: ["/usr/bin/env"])
    monkeypatch.setattr(rehearse.sys, "platform", "darwin")
    target = tmp_path / "run.json"
    monkeypatch.setattr(
        sys,
        "argv",
        ["rehearse.py", "Sort out dinner.", "--letter", "Hello!", "--choose", "future", "--json", str(target)],
    )
    rehearse.main()
    packet = json.loads(target.read_text())
    assert len(packet["futures"]) == 3
    assert len(packet["differences"]) == 3
    assert all(pair["share"] < 1 for pair in packet["differences"])
    assert packet["comparison"]["phase"] == "verified"
    assert all(item["came_true"] for item in packet["comparison"]["items"])
    assert "Comparison for future" in capsys.readouterr().out


@pytest.mark.parametrize("layout", ["intermediate", "direct", "relative", "regular"])
def test_sandbox_keeps_the_python_directory_link(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, layout: str) -> None:
    base = tmp_path.resolve() / "python-3.15.3"
    (base / "bin").mkdir(parents=True)
    (base / "bin" / "python3.15").touch()
    prefix = tmp_path / "venv"
    python = prefix / "bin" / "python"
    python.parent.mkdir(parents=True)
    link = base
    if layout in {"intermediate", "relative"}:
        link = base.with_name("python-3.15")
        link.symlink_to(base, target_is_directory=True)
    if layout == "regular":
        python.touch()
    else:
        target = link / "bin" / "python3.15"
        python.symlink_to(os.path.relpath(target, python.parent) if layout == "relative" else target)

    monkeypatch.setattr(sys, "prefix", str(prefix))
    monkeypatch.setattr(sys, "base_prefix", str(base))
    argv = rehearse.sandbox(tmp_path / "past")
    assert f"PYTHON_BASE={base}" in argv
    assert f"PYTHON_LINK={link}" in argv


@pytest.mark.skipif(sys.platform != "darwin", reason="Uses the macOS rehearsal profile.")
def test_local_ghost_can_read_only_its_own_temporary_folder(tmp_path: Path) -> None:
    import subprocess

    own = tmp_path / "past"
    own.mkdir()
    sibling = tmp_path / "present.txt"
    sibling.write_text("present")
    argv = rehearse.sandbox(own)
    probe = subprocess.run([*argv, "/usr/bin/true"], capture_output=True, check=False)  # noqa: S603
    if b"sandbox_apply: Operation not permitted" in probe.stderr:
        pytest.skip("This sandbox does not permit a nested macOS sandbox.")
    assert probe.returncode == 0, probe.stderr
    script = (
        "from pathlib import Path; import sys; Path('own').write_text('yes'); assert Path('own').read_text()=='yes'\n"
        "try: Path(sys.argv[1]).read_text()\nexcept PermissionError: pass\nelse: raise AssertionError('read sibling')"
    )
    result = subprocess.run(  # noqa: S603
        [*argv, sys.executable, "-c", script, str(sibling)], cwd=own, capture_output=True, check=False
    )
    assert result.returncode == 0, result.stderr
