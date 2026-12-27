"""The connector transport owns retries, delivery classification and bounded response decoding."""

import asyncio
import json as json_codec
import logging
import re
import time
from collections.abc import Awaitable, Callable, Mapping
from contextlib import nullcontext, suppress
from contextvars import ContextVar
from copy import copy
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Literal

import httpx

from keeper.application.errors import (
    DeliveryRejected,
    DeliveryUnknown,
    ModelUnavailable,
    ReadFailure,
    ToolRefused,
    current_run,
    warn_attempt,
)

_JSON_LIMIT = 5 * 1024**2
_ACTIVE = ContextVar("keeper_gateway_request", default=False)


def _outside_gateway(record: logging.LogRecord) -> bool:
    # httpx logs the request URL and httpcore can log Location headers. Only suppress our own exchanges.
    return not _ACTIVE.get() and current_run.get() == "unavailable"


for _logger in (
    "httpx",
    "httpcore.http11",
    "httpcore.http2",
    "httpcore.connection",
    "httpcore.proxy",
    "httpcore.socks",
):
    logging.getLogger(_logger).addFilter(_outside_gateway)

type Multipart = list[tuple[str, tuple[None, str] | tuple[str, bytes, str]]]
type _Mode = Literal["read", "write", "model"]


class ContentTooLarge(ReadFailure, ToolRefused):
    """The content cannot fit in the caller's byte budget."""


class WriteRejected(DeliveryRejected):
    pass


class _Failure(Exception):
    def __init__(
        self, reason: str, status: int | None = None, *, rejected: bool = False, retry: bool = False, delay: float = 0
    ) -> None:
        super().__init__(reason)
        self.status = status
        self.rejected = rejected
        self.retry = retry
        self.delay = delay


class _Unauthorized(_Failure):
    """Only a 401 from this connector can signal a credential renewal."""


@dataclass(slots=True)
class _Renewal:
    seconds: float
    probing: asyncio.Event | None = None

    def release(self) -> None:
        if self.probing is not None:
            self.probing.set()
            self.probing = None


def _delay(response: httpx.Response) -> float:
    value = response.headers.get("Retry-After", "")
    try:
        seconds = float(value)
    except ValueError:
        try:
            seconds = (parsedate_to_datetime(value) - datetime.now(UTC)).total_seconds()
        except ValueError, TypeError, OverflowError:
            seconds = 1
    return min(10, max(0, seconds))


def _service_message(content: bytes) -> str:
    try:
        data = json_codec.loads(content)
    except ValueError, RecursionError:
        return "Service error."
    if not isinstance(data, dict):
        return "Service error."
    message: object = data.get("message") or data.get("error")
    if not isinstance(message, str) or not message.strip():
        return "Service error."
    # Keep ordinary service prose up to the first URL, query, header, or structured value.
    words = []
    length = 0
    for word in str(message).strip().splitlines()[0].split():
        if (
            not re.fullmatch(r"[\w.,!'()-]+(?::cloud[.']?)?", word)
            or re.search(r"\w\.[a-z]", word, re.IGNORECASE)
            or word.casefold() in {"bearer", "basic"}
        ):
            words.append("[redacted]")
            break
        words.append(word)
        length += len(word) + 1
        if length >= 300:
            break
    return " ".join(words)


def _check_download(url: httpx.URL, host: str | None) -> None:
    if host is not None and url.scheme != "https":
        raise _Failure("Download requires an HTTPS host.")
    if url.scheme not in {"http", "https"} or not url.host or url.userinfo:
        raise _Failure("Invalid download host.")
    if host is not None and url.host != host and not url.host.endswith("." + host):
        raise _Failure("Download host is outside the allowed domain.")


async def _limited(response: httpx.Response, limit: int) -> bytes:
    length = response.headers.get("Content-Length", "")
    if length.isdecimal() and int(length) > limit:
        raise ContentTooLarge(f"Content exceeds {limit // 1024} KiB ({limit} bytes).", operation="read response body")
    result = bytearray()
    async for chunk in response.aiter_bytes(chunk_size=65536):
        if len(result) + len(chunk) > limit:
            raise ContentTooLarge(
                f"Content exceeds {limit // 1024} KiB ({limit} bytes).", operation="read response body"
            )
        result.extend(chunk)
    return bytes(result)


class Gateway:
    def __init__(
        self,
        base_url: str,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        retry: bool = True,
        renewal: float = 0,
    ) -> None:
        self._client = httpx.AsyncClient(base_url=base_url, transport=transport, trust_env=False)
        self._sleep = sleep
        self._now = monotonic
        self._retries = 2 if retry else 0
        self._renewal = _Renewal(renewal if retry else 0)

    def without_transient_retries(self) -> Gateway:
        """Share the client and credential wait with a caller that owns its own ordinary retries."""
        gateway = copy(self)
        gateway._retries = 0
        return gateway

    async def aclose(self) -> None:
        await self._client.aclose()

    async def read_json[T](
        self,
        operation: str,
        path: str,
        decode: Callable[[bytes], T],
        *,
        params: Mapping[str, str] | None = None,
        slots: asyncio.Semaphore | None = None,
    ) -> T:
        return await self._request("read", operation, path, decode, params=params, slots=slots)

    async def write_json[T](
        self,
        operation: str,
        path: str,
        decode: Callable[[bytes], T],
        *,
        json: object = None,
        files: Multipart | None = None,
        conflict: Callable[[bytes], T] | None = None,
        if_match: str | None = None,
    ) -> T:
        return await self._request(
            "write", operation, path, decode, json=json, files=files, conflict=conflict, if_match=if_match
        )

    async def model_json[T](self, operation: str, path: str, decode: Callable[[bytes], T], *, json: object) -> T:
        return await self._request("model", operation, path, decode, json=json)

    async def download(self, operation: str, path: str, limit: int, *, host: str | None = None) -> bytes:
        return await self._request("read", operation, path, bytes, download_limit=limit, host=host)

    async def _request[T](
        self,
        mode: _Mode,
        operation: str,
        path: str,
        decode: Callable[[bytes], T],
        *,
        params: Mapping[str, str] | None = None,
        json: object = None,
        files: Multipart | None = None,
        conflict: Callable[[bytes], T] | None = None,
        if_match: str | None = None,
        download_limit: int | None = None,
        host: str | None = None,
        slots: asyncio.Semaphore | None = None,
    ) -> T:
        limit = _JSON_LIMIT if download_limit is None else download_limit
        timeout = httpx.Timeout(60, connect=10, read=120 if mode == "model" else 60)

        async def exchange() -> T:
            # Only live exchanges consume listing slots. A paused request owns no connection or permit.
            with _ACTIVE.set(True):
                try:
                    async with slots or nullcontext():
                        return await send()
                except httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout:
                    raise _Failure("Connection was not made.", rejected=True, retry=True) from None
                except httpx.RequestError, httpx.StreamError:
                    raise _Failure("Connection interrupted.", retry=mode == "read") from None
                except httpx.InvalidURL:
                    raise _Failure("Invalid request address.") from None

        async def send() -> T:
            url = httpx.URL(path)
            if host is not None or (url.is_absolute_url and download_limit is not None):
                _check_download(url, host)
            for _ in range(11):
                async with self._client.stream(
                    "GET" if mode == "read" else "POST",
                    url,
                    params=params,
                    json=json,
                    files=files,
                    headers={"If-Match": if_match} if if_match is not None else None,
                    timeout=timeout,
                    follow_redirects=False,
                ) as response:
                    status = response.status_code
                    base, target = self._client.base_url, response.request.url
                    connector = (
                        target.scheme == base.scheme
                        and target.netloc == base.netloc
                        and target.path.startswith(base.path)
                    )
                    # A connector redirect confirms recovery even if the file host takes a long time.
                    if connector and (response.is_success or response.next_request is not None):
                        self._renewal.release()
                    if download_limit is not None and response.next_request is not None:
                        url = response.next_request.url
                        _check_download(url, host)
                        continue
                    if response.is_success:
                        try:
                            return decode(await _limited(response, limit))
                        except ContentTooLarge as error:
                            if download_limit is not None:
                                raise ContentTooLarge(
                                    f"{operation} (HTTP {status}): {error}", status, operation=operation
                                ) from None
                            raise _Failure(str(error), status, retry=mode == "read") from None
                        except (
                            httpx.RequestError,
                            httpx.StreamError,
                            ValueError,
                            TypeError,
                            KeyError,
                            IndexError,
                            RecursionError,
                        ):
                            raise _Failure("Unreadable response.", status, retry=mode == "read") from None
                    try:
                        content = await _limited(response, _JSON_LIMIT)
                    except httpx.RequestError, httpx.StreamError, ContentTooLarge:
                        content = b""
                    if status == 409 and conflict is not None:
                        try:
                            return conflict(content)
                        except ValueError, TypeError, KeyError, IndexError:
                            pass
                    if status == 401 and connector:
                        raise _Unauthorized(_service_message(content), status, rejected=True)
                    raise _Failure(
                        _service_message(content),
                        status,
                        rejected=response.is_client_error and not (status == 412 and if_match is not None),
                        retry=status == 429 or (response.is_server_error and mode == "read"),
                        delay=_delay(response) if status == 429 else 0,
                    )
            raise _Failure("Too many download redirects.")

        return await self._attempts(mode, operation, exchange)

    async def _attempts[T](self, mode: _Mode, operation: str, exchange: Callable[[], Awaitable[T]]) -> T:
        retries = 0 if mode == "model" else self._retries
        renewal = self._renewal
        deadline = None
        delay = 2
        probe = None
        try:
            while True:
                try:
                    return await exchange()
                except _Failure as error:
                    failure = error
                if isinstance(failure, _Unauthorized) and mode != "model" and renewal.seconds > 0:
                    now = self._now()
                    if deadline is None:
                        deadline = now + renewal.seconds
                        warn_attempt(current_run.get(), f"{mode} renewal", ReadFailure("", 401, operation=operation))
                    remaining = deadline - now
                    if remaining <= 0:
                        break
                    # One caller probes. Every peer can still make its own last attempt at its deadline.
                    if renewal.probing is None:
                        probe = renewal.probing = asyncio.Event()
                    if probe is renewal.probing:
                        await self._sleep(min(delay, remaining))
                        delay = min(15, delay * 2)
                    else:
                        with suppress(TimeoutError):
                            async with asyncio.timeout(remaining):
                                await renewal.probing.wait()
                    continue
                if not failure.retry or not retries:
                    break
                warn_attempt(current_run.get(), f"{mode} retry", ReadFailure("", failure.status, operation=operation))
                retries -= 1
                if failure.delay:
                    await self._sleep(failure.delay)
        finally:
            # Cancellation or a failed probe must not strand waiters or release a newer probe.
            if probe is not None and probe is renewal.probing:
                renewal.release()

        status = f" (HTTP {failure.status})" if failure.status is not None else ""
        message = f"{operation}{status}: {failure}"[:300]
        if mode == "model":
            raise ModelUnavailable(message, failure.status, operation=operation)
        if mode == "read":
            raise ReadFailure(message, failure.status, operation=operation)
        if failure.rejected:
            raise WriteRejected(message, failure.status, operation=operation)
        raise DeliveryUnknown(message, failure.status, operation=operation)
