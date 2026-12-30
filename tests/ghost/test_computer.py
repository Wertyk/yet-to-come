import asyncio
import json
import os
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
from ghost.adapters import shell
from ghost.adapters.disk import Disk
from ghost.adapters.shell import Shell
from ghost.application.ports import ShellResult
from ytc_contract.messages import FILE_BYTES

from tests.ghost.support import wait_for_exit, wait_for_file
from tests.timing import HANG_TIMEOUT


def test_path_outside_the_folder_is_refused(tmp_path: Path) -> None:
    root = tmp_path / "life"
    root.mkdir()
    disk = Disk(root)
    (tmp_path / "other").write_bytes(b"outside")
    (root / "shortcut").symlink_to(tmp_path, target_is_directory=True)
    for path in ("../other", str(tmp_path / "other"), "shortcut/other"):
        with pytest.raises(ValueError, match="inside"):
            disk.read(path)
    (root / "files").symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(ValueError, match="inside"):
        disk.save("never.txt", b"no")
    assert not (tmp_path / "never.txt").exists()


def test_download_names_and_reads_are_local_and_bounded(tmp_path: Path) -> None:
    disk = Disk(tmp_path)
    data = b"x" * FILE_BYTES
    first = disk.save("../menu.txt", data)
    second = disk.save(r"folder\menu.txt", b"second")
    assert first == "files/menu.txt"
    assert first != second
    assert Path(second).suffix == ".txt"
    assert disk.read(first) == data
    assert disk.read(second) == b"second"
    (tmp_path / "inside").symlink_to(tmp_path / first)
    assert disk.read("inside") == data
    (tmp_path / "large").write_bytes(data + b"x")
    with pytest.raises(ValueError, match="256"):
        disk.read("large")
    os.mkfifo(tmp_path / "pipe")
    with pytest.raises(ValueError, match="regular file"):
        disk.read("pipe")


async def test_wrapper_stands_before_the_shell(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GHOST_TEST_MARKER", "host")
    wrapper = tmp_path / "wrapper"
    wrapper.write_text('#!/bin/sh\nprintf "wrapper %s %s\\n" "$1" "$2"\nexec "$@"\n')
    wrapper.chmod(0o700)
    result = await Shell(tmp_path, wrapper=(str(wrapper),)).run(
        'pwd; printf "%s\\n" "$HOME" "$TMPDIR" "${GHOST_TEST_MARKER-unset}"; '
        'read line || printf "no stdin\\n"; printf "\\377" >&2; exit 7'
    )
    assert result.output.splitlines() == [
        "wrapper bash -c",
        str(tmp_path),
        str(tmp_path),
        str(tmp_path),
        "unset",
        "no stdin",
        "�",
    ]
    assert result.exit_code == 7
    assert not result.timed_out


@pytest.mark.parametrize("redirection", ["", ">/dev/null 2>&1"])
async def test_background_child_is_gone(tmp_path: Path, redirection: str) -> None:
    async with asyncio.timeout(HANG_TIMEOUT):
        result = await Shell(tmp_path).run(f"sleep 60 {redirection} & echo $!")
        assert not result.timed_out
        assert result.exit_code == 0
        await wait_for_exit(int(result.output.strip()))


async def run_until_ready(tmp_path: Path, command: str) -> ShellResult:
    # Expire the command's deadline only once the child has produced the output under test.
    deadline = asyncio.timeout(None)
    with patch.object(shell, "asyncio", wraps=asyncio) as timers:
        timers.timeout.return_value = deadline
        async with asyncio.timeout(HANG_TIMEOUT), asyncio.TaskGroup() as group:
            task = group.create_task(Shell(tmp_path).run(command))
            await wait_for_file(tmp_path / "ready")
            deadline.reschedule(0)
    return task.result()


async def test_endless_output_is_cut(tmp_path: Path) -> None:
    result = await run_until_ready(tmp_path, "yes x | head -n 40000; touch ready; exec yes x")
    assert result.timed_out
    assert result.output.startswith("x\n" * 32768)
    assert "omitted" in result.output[65536:].lower()
    assert len(result.output) < 65800


async def test_slow_command_is_killed(tmp_path: Path) -> None:
    result = await run_until_ready(tmp_path, "sleep 60 & echo $!; touch ready; wait")
    assert result.timed_out
    assert result.exit_code != 0
    await wait_for_exit(int(result.output.strip()))


@pytest.mark.parametrize("wrapper", [None, "[]", "false", "{}", '[""]', json.dumps(["echo", 1])])
async def test_ghost_does_not_start_unsealed(tmp_path: Path, wrapper: str | None) -> None:
    env = {"PATH": os.defpath, "GHOST_HOME": str(tmp_path), "PYTHONDONTWRITEBYTECODE": "1"}
    if wrapper is not None:
        env["GHOST_SHELL_WRAPPER"] = wrapper
    child = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "ghost.bootstrap",
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    try:
        async with asyncio.timeout(HANG_TIMEOUT):
            output, _ = await child.communicate()
    finally:
        if child.returncode is None:
            child.kill()
            await child.wait()
    assert child.returncode != 0
    assert b"GHOST_SHELL_WRAPPER" in output
    assert b"Traceback" not in output


def test_numbered_download_still_fits_a_full_length_filename(tmp_path: Path) -> None:
    disk = Disk(tmp_path)
    limit = os.pathconf(tmp_path, "PC_NAME_MAX")
    name = "n" * (limit - 4) + ".txt"
    first = disk.save(name, b"one")
    second = disk.save(name, b"two")
    assert first != second
    assert second.endswith("-2.txt")
    assert disk.read(first) == b"one"
    assert disk.read(second) == b"two"
