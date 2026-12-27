"""Discover connector identities and write settings inside the keeper."""

import asyncio

from keeper.adapters.settings import InvitationError
from keeper.bootstrap import configure


def main() -> None:
    try:
        changed = asyncio.run(configure())
    except InvitationError as error:
        raise SystemExit(str(error)) from None
    except Exception:
        raise SystemExit("Check the keeper's three connected providers and Family, Work and owner inboxes.") from None
    print("changed" if changed else "current")  # noqa: T201


if __name__ == "__main__":
    main()
