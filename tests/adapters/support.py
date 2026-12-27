"""Recorded exchanges. Tests change individual fields for cases the platform probe did not exercise."""

import json
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import Any, Protocol

import httpx
from keeper.adapters.gateway import Gateway

ROOT = Path(__file__).resolve().parents[1] / "fixtures"
BASE = "http://gateway.example/v1/gateway/provider/demo"
type Handler = (
    Callable[[httpx.Request], httpx.Response] | Callable[[httpx.Request], Coroutine[None, None, httpx.Response]]
)


class Connect(Protocol):
    def __call__(self, handler: Handler, *, renewal: float = 0, retry: bool = True) -> Gateway: ...


def recorded(name: str) -> dict[str, Any]:
    return json.loads((ROOT / (name + ".json")).read_bytes())


def body(name: str) -> dict[str, Any]:
    return recorded(name)["body"]


def response(name: str) -> httpx.Response:
    exchange = recorded(name)
    return httpx.Response(exchange["status"], json=exchange["body"])


def route(request: httpx.Request) -> str:
    assert request.url.host == "gateway.example"
    prefix = httpx.URL(BASE).path
    assert request.url.path.startswith(prefix + "/")
    return request.url.path.removeprefix(prefix)
