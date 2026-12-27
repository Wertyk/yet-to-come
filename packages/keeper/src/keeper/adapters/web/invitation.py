"""Invitation checks run before routing, body parsing and all household reads."""

import secrets
from pathlib import Path

from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

COOKIE = "ytc_invitation"
DETAIL = "This house opens by invitation, so use the link you were given."


class Invitation:
    def __init__(self, token: str, static: Path, closed: str, *, secure: bool) -> None:
        self.token = token.encode("ascii")
        self.secure = secure
        self.closed = closed
        # Match the decoded ASGI path exactly. Never let a filesystem alias open the home page.
        self.open_paths = {"/health"} | {
            "/static/" + asset.relative_to(static).as_posix()
            for asset in static.rglob("*")
            if asset.is_file() and asset.suffix.lower() != ".html"
        }

    def matches(self, candidate: str) -> bool:
        return candidate.isascii() and secrets.compare_digest(candidate.encode("ascii"), self.token)

    def _has_cookie(self, request: Request) -> bool:
        matched = False
        for header in request.headers.getlist("cookie"):
            for pair in header.split(";"):
                name, separator, value = pair.strip(" \t").partition("=")
                if name != COOKIE or not separator:
                    continue
                if len(value) >= 2 and value[0] == value[-1] == '"':
                    value = value[1:-1]
                # Recover the original header bytes and compare every occurrence, even after a match.
                matched |= secrets.compare_digest(self.token, value.encode("latin-1"))
        return matched

    def check(self, request: Request) -> Response | None:
        path = request.scope["path"]
        if path.startswith("/invite/"):
            token = path.removeprefix("/invite/").removesuffix("/")
            if request.method not in {"GET", "HEAD"} or not self.matches(token):
                return self.refuse(path)
            response = RedirectResponse("/", status_code=303)
            if request.method == "GET":
                response.set_cookie(
                    COOKIE, token, max_age=30 * 86400, path="/", secure=self.secure, httponly=True, samesite="lax"
                )
            return response
        return None if self._has_cookie(request) else self.refuse(path)

    def refuse(self, path: str) -> Response:
        if path.lstrip("/").partition("/")[0] == "api":
            return JSONResponse({"detail": DETAIL}, status_code=403)
        return HTMLResponse(self.closed, status_code=403)
