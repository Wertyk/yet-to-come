import secrets
from datetime import UTC, date
from hashlib import blake2b
from ipaddress import IPv6Address, ip_address

from starlette.requests import Request

from keeper.application.ports import Clock


class Visitors:
    def __init__(self, header: str, clock: Clock) -> None:
        self.header = header
        self.clock = clock
        self._day: date | None = None
        self._salt = b""

    def __call__(self, request: Request) -> bytes | None:
        if not self.header:
            return None
        day = self.clock.now().astimezone(UTC).date()
        if day != self._day:
            self._day, self._salt = day, secrets.token_bytes(32)
        values = request.headers.getlist(self.header)
        value = values[0].strip() if len(values) == 1 else ""
        try:
            address = ip_address(value)
            if isinstance(address, IPv6Address):
                if address.scope_id is not None:
                    raise ValueError
                network = address.packed[:8]
            else:
                network = address.packed
        except ValueError:
            network = b""
        return blake2b(network, key=self._salt, digest_size=16).digest()
