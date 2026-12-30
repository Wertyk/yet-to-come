import asyncio
import os
import shlex
import shutil
import signal
import subprocess
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from ghost import bootstrap
from ghost.adapters import jail
from ghost.adapters.shell import Shell

from tests.ghost.support import BRIEF
from tests.timing import HANG_TIMEOUT


def test_wrapper_mounts_life_after_masking_tmp() -> None:
    folder = Path("/tmp/ghost/life with spaces")  # noqa: S108 -- tests argv only
    assert jail.wrapper(folder, 1001, 1002) == tuple(
        shlex.split(
            "sudo -n unshare --pid --fork --kill-child --mount-proc -- "
            "setpriv --reuid=1001 --regid=1002 --clear-groups -- "
            "bwrap --ro-bind / / --tmpfs /tmp --tmpfs /run --tmpfs /.sprite --tmpfs /home --dev /dev --proc /proc "
            "--bind '/tmp/ghost/life with spaces' '/tmp/ghost/life with spaces' --chdir '/tmp/ghost/life with spaces' "
            "--unshare-all --unshare-user --disable-userns --die-with-parent --cap-drop ALL"
        )
    )


@pytest.mark.parametrize(
    ("code", "output", "healthy"),
    [
        (0, "False\nlo\n", True),
        (1, "False\nlo\n", False),
        (0, "True\nlo\n", False),
        (0, "False\nlo eth0\n", False),
        (0, "", False),
    ],
)
def test_sealed_startup_checks_observations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int, output: str, healthy: bool
) -> None:
    monkeypatch.setenv("GHOST_SEALED", "1")
    monkeypatch.delenv("GHOST_SHELL_WRAPPER", raising=False)
    with patch.object(jail.subprocess, "run", return_value=subprocess.CompletedProcess([], code, output)) as run:
        if healthy:
            bootstrap.create_app(tmp_path)
        else:
            with pytest.raises(SystemExit, match="cage"):
                bootstrap.create_app(tmp_path)
    argv = run.call_args.args[0]
    folder = Path(argv[argv.index("--chdir") + 1])
    assert folder.parent == tmp_path
    assert tuple(argv[:-3]) == jail.wrapper(folder, os.getuid(), os.getgid())
    assert argv[-3:-1] == ["bash", "-c"]
    assert not folder.exists()


async def test_each_sealed_run_uses_its_own_life_mount(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GHOST_SEALED", "1")
    monkeypatch.delenv("GHOST_SHELL_WRAPPER", raising=False)
    with patch.object(jail, "check"):
        app = bootstrap.create_app(tmp_path)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://ghost") as client,
    ):
        folders = []
        with patch.object(bootstrap, "Shell", wraps=Shell) as shell:
            for run_id in ("first", "second"):
                response = await client.post("/runs", json={**BRIEF.model_dump(mode="json"), "run_id": run_id})
                assert response.status_code == 201
                folder, wrapper = shell.call_args.args
                assert folder.parent == tmp_path
                assert wrapper == jail.wrapper(folder, os.getuid(), os.getgid())
                folders.append(folder)
        assert folders[0] != folders[1]


def test_missing_cage_ends_startup_with_one_sentence(tmp_path: Path) -> None:
    with patch.object(jail.subprocess, "run", side_effect=FileNotFoundError), pytest.raises(SystemExit, match="cage"):
        jail.check(tmp_path)


@pytest.mark.parametrize("value", ["", '["bash"]'])
def test_sealed_ghost_refuses_any_custom_wrapper(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("GHOST_SEALED", "1")
    monkeypatch.setenv("GHOST_SHELL_WRAPPER", value)
    with pytest.raises(SystemExit, match="GHOST_SHELL_WRAPPER"):
        bootstrap.create_app(tmp_path)


async def test_kill_retries_until_the_child_can_receive_the_signal(tmp_path: Path) -> None:
    attempts = 0
    kill = os.killpg

    def denied_once(pid: int, sig: signal.Signals) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise PermissionError
        kill(pid, sig)

    with patch("os.killpg", side_effect=denied_once):
        result = await Shell(tmp_path, timeout=0.05).run("sleep 60")
    assert attempts == 2
    assert result.timed_out


@pytest.mark.skipif(shutil.which("bwrap") is None, reason="bubblewrap is not installed")
async def test_real_cage_keeps_only_the_life_files(tmp_path: Path) -> None:
    jail.check(tmp_path)
    shell = Shell(tmp_path, jail.wrapper(tmp_path, os.getuid(), os.getgid()))
    written = await shell.run("cat <(echo ok) > kept && echo scratch > /tmp/once")
    assert written.exit_code == 0
    result = await shell.run('test ! -e /tmp/once && cat kept && python3 -c "print(6*7)"')
    assert result.exit_code == 0
    assert result.output == "ok\n42\n"


async def test_permanent_permission_denial_does_not_hold_the_life(tmp_path: Path) -> None:
    kill_group = os.killpg
    with patch("os.killpg", side_effect=PermissionError) as kill:
        try:
            async with asyncio.timeout(HANG_TIMEOUT):
                result = await Shell(tmp_path, timeout=0.01).run("sleep 60")
        finally:
            if kill.called:
                kill_group(kill.call_args.args[0], signal.SIGKILL)
    assert result.timed_out
    assert result.exit_code == 124
    assert kill.call_count > 1
