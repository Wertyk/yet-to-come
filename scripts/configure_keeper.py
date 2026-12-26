"""Discover connector identities and write settings inside the keeper."""

import asyncio

from keeper.bootstrap import configure

if __name__ == "__main__":
    try:
        changed = asyncio.run(configure())
    except Exception:
        raise SystemExit("Check the keeper's three connected providers and Family, Work and owner inboxes.") from None
    print("changed" if changed else "current")  # noqa: T201
