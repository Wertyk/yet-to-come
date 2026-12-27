import asyncio
from collections.abc import Awaitable, Callable, Mapping
from urllib.parse import quote

import httpx
from pydantic import TypeAdapter
from ytc_contract.messages import Brief, Ghost, GhostRequest, KeeperReply, WireModel

from keeper.application.errors import current_run, warn_attempt

_REQUEST = TypeAdapter(GhostRequest)
# A full transcript plus its tool schemas, default fields and JSON envelope.
_PACKET_LIMIT = 2 * 1024 * 1024


async def _packet(response: httpx.Response) -> GhostRequest:
    if response.headers.get("Content-Encoding", "identity").strip().lower() != "identity":
        raise ValueError("Unsupported ghost packet encoding.")
    if int(response.headers.get("Content-Length", "0")) > _PACKET_LIMIT:
        raise ValueError("The ghost packet exceeds the size limit.")
    data = bytearray()
    async for chunk in response.aiter_raw():
        if len(data) + len(chunk) > _PACKET_LIMIT:
            raise ValueError("The ghost packet exceeds the size limit.")
        data.extend(chunk)
    return _REQUEST.validate_json(data)


class GhostFleet:
    def __init__(
        self,
        client: httpx.AsyncClient,
        base_urls: Mapping[Ghost, str],
        stop: Callable[[Ghost], Awaitable[None]],
        *,
        health_timeout: float = 30,
        health_interval: float = 0.25,
    ) -> None:
        self.client = client
        self.urls = {ghost: base.rstrip("/") for ghost, base in base_urls.items()}
        self.stop = stop
        self.health_timeout = health_timeout
        self.health_interval = health_interval

    async def reset(self, ghost: Ghost) -> None:
        await self.stop(ghost)
        async with asyncio.timeout(self.health_timeout):
            while True:
                try:
                    async with self.client.stream(
                        "GET", self.urls[ghost] + "/health", follow_redirects=False
                    ) as health:
                        if health.status_code == 200:
                            return
                except httpx.TransportError:
                    pass
                await asyncio.sleep(self.health_interval)

    async def _request(
        self,
        method: str,
        url: str,
        body: WireModel | None = None,
        params: dict[str, int] | None = None,
    ) -> GhostRequest | None:
        data = body.model_dump_json().encode() if body is not None else None
        headers = {"Content-Type": "application/json"} if data is not None else {}
        headers["Accept-Encoding"] = "identity"
        retry = True
        while True:
            try:
                async with self.client.stream(
                    method, url, params=params, content=data, headers=headers, timeout=30, follow_redirects=False
                ) as response:
                    response.raise_for_status()
                    if method == "POST" or response.status_code == 204:
                        return None
                    return await _packet(response)
            except httpx.TransportError as error:
                if not retry:
                    raise
                warn_attempt(current_run.get(), f"ghost {method} retry", error)
                retry = False

    async def begin(self, ghost: Ghost, brief: Brief) -> None:
        await self._request("POST", self.urls[ghost] + "/runs", body=brief)

    def _run_url(self, ghost: Ghost, run_id: str) -> str:
        return self.urls[ghost] + "/runs/" + quote(run_id, safe="")

    async def next(self, ghost: Ghost, run_id: str, after: int) -> GhostRequest | None:
        return await self._request("GET", self._run_url(ghost, run_id) + "/next", params={"after": after})

    async def reply(self, ghost: Ghost, run_id: str, reply: KeeperReply) -> None:
        await self._request("POST", self._run_url(ghost, run_id) + "/reply", body=reply)
