"""Linux command isolation for the sealed Sprite."""

import os
import subprocess
from pathlib import Path


def wrapper(folder: Path, uid: int, gid: int) -> tuple[str, ...]:
    life = str(folder)
    # Keep each mount's source and destination together so their order is visible.
    # fmt: off
    return (
        "sudo", "-n", "unshare", "--pid", "--fork", "--kill-child", "--mount-proc", "--",
        "setpriv", f"--reuid={uid}", f"--regid={gid}", "--clear-groups", "--",
        "bwrap", "--ro-bind", "/", "/",
        "--tmpfs", "/tmp", "--tmpfs", "/run", "--tmpfs", "/.sprite", "--tmpfs", "/home",  # noqa: S108 -- mount points
        "--dev", "/dev", "--proc", "/proc",
        "--bind", life, life, "--chdir", life,
        "--unshare-all", "--unshare-user", "--disable-userns", "--die-with-parent", "--cap-drop", "ALL",
    )
    # fmt: on


def check(folder: Path) -> None:
    command = (
        """python3 -I -c 'import os, socket; print(os.path.lexists("/.sprite/api.sock")); """
        """print(" ".join(name for _, name in socket.if_nameindex()))'"""
    )
    failure = "The ghost could not verify socket and network isolation inside its cage."
    try:
        result = subprocess.run(  # noqa: S603
            [*wrapper(folder, os.getuid(), os.getgid()), "bash", "-c", command],
            cwd=folder,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=5,
            text=True,
            errors="replace",
            check=False,
        )
    except OSError, subprocess.TimeoutExpired:
        raise SystemExit(failure) from None
    if result.returncode or result.stdout.splitlines() != ["False", "lo"]:
        raise SystemExit(failure)
