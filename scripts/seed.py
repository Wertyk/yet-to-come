"""Install or check the versioned demo using the keeper's private settings."""

import argparse
import asyncio
import sys

from keeper.adapters.seed import UnresolvedDelivery
from keeper.adapters.settings import connected_settings
from keeper.bootstrap import connected_seed


async def run(*, write: bool) -> int:
    async with connected_seed(connected_settings()) as seed:
        if write:
            files, letters = await seed.write()
            print(f"Seed wrote {files} files and sent {letters} letters. Matching items skipped.")  # noqa: T201
            return 0
        else:
            issues = await seed.check()
            for issue in issues:
                print(issue, file=sys.stderr)  # noqa: T201
            if issues:
                return 1
    print("Seed matches.")  # noqa: T201
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--write", action="store_true")
    mode.add_argument("--check", action="store_true")
    try:
        raise SystemExit(asyncio.run(run(write=parser.parse_args().write)))
    except UnresolvedDelivery as error:
        raise SystemExit(str(error)) from None
    except Exception as error:
        raise SystemExit(
            f"Seed failed ({type(error).__name__}). Check the seed state, inbox labels and Box world."
        ) from None
