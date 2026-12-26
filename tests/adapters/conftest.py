from collections.abc import AsyncIterator
from contextlib import AsyncExitStack

import httpx
import pytest
from keeper.adapters.gateway import Gateway

from tests.adapters.support import BASE, Connect, Handler
from tests.application.fakes import ManualClock


@pytest.fixture
def clock() -> ManualClock:
    return ManualClock()


@pytest.fixture
async def connect(clock: ManualClock) -> AsyncIterator[Connect]:
    async with AsyncExitStack() as stack:

        def make(handler: Handler) -> Gateway:
            gateway = Gateway(BASE, transport=httpx.MockTransport(handler), sleep=clock.sleep)
            stack.push_async_callback(gateway.aclose)
            return gateway

        yield make
