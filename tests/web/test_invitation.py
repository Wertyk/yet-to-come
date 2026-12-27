import re
import secrets
from http.cookies import SimpleCookie
from unittest.mock import patch

import httpx
import pytest
from keeper.adapters.settings import Settings
from keeper.bootstrap import service_app

from tests.web.test_limits import house
from tests.web.test_routes import CSP

INVITATION = "House_with-3-windows-1"
LINK = "/invite/" + INVITATION
COOKIE = "ytc_invitation=" + INVITATION
DETAIL = "This house opens by invitation, so use the link you were given."


def private(response: httpx.Response, status: int) -> None:
    assert response.status_code == status
    assert response.headers["x-robots-tag"] == "noindex"
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["content-security-policy"] == CSP
    assert response.headers["referrer-policy"] == "no-referrer"
    assert INVITATION not in response.text
    if status != 303:
        assert "set-cookie" not in response.headers


@pytest.mark.parametrize("public_url", ["", "http://local", "https://local/"])
@pytest.mark.parametrize("suffix", ["", "/"])
async def test_invitation_redirect_and_cookie(public_url: str, suffix: str) -> None:
    app = service_app(Settings(invitation=INVITATION, public_url=public_url, database=":memory:"))
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://local") as client,
    ):
        head = await client.head(LINK + suffix)
        private(head, 303)
        assert head.headers["location"] == "/"
        assert "set-cookie" not in head.headers
        assert not head.content
        private(await client.get("/"), 403)
        entered = await client.get(LINK + suffix)
        private(entered, 303)
        assert entered.headers["location"] == "/"
        cookie = SimpleCookie(entered.headers["set-cookie"])["ytc_invitation"]
        assert cookie.value == INVITATION
        assert cookie["httponly"]
        assert cookie["samesite"].lower() == "lax"
        assert cookie["path"] == "/"
        assert cookie["max-age"] == str(30 * 86400)
        assert bool(cookie["secure"]) == public_url.startswith("https://")
        for path in ("/", "/api/world", "/static/index.html", "/replay", "/api/replay"):
            private(await client.get(path), 200)
        private(await client.get("/unknown"), 404)
        private(await client.get("/invite/wrong"), 403)


async def test_invitation_link_ignores_all_cookies() -> None:
    app = service_app(Settings(invitation=INVITATION))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as client:
        prefs = 'prefs={"a":"b, c"}'
        entered = await client.get(LINK, headers={"cookie": prefs})
        private(entered, 303)
        assert entered.headers["location"] == "/"
        assert client.cookies["ytc_invitation"] == INVITATION
        private(await client.get("/", headers={"cookie": f"{prefs}; {COOKIE}"}), 200)

        odd = [(b"cookie", b"flag; ytc_invitation=\xff; ytc_invitation=old")]
        with patch.object(secrets, "compare_digest", wraps=secrets.compare_digest) as compare:
            private(await client.head(LINK + "/", headers=odd), 303)
            private(await client.get(LINK, headers=odd), 303)
        assert compare.call_count == 2  # Only the two link tokens.
        for suffix in ("//", "%20", "/extra", "x"):
            private(await client.get(LINK + suffix, headers={"cookie": COOKIE}), 403)


async def test_without_a_cookie_the_house_has_one_face_and_only_assets_and_health_are_open() -> None:
    # No lifespan or driver. Even a read of the repository would fail.
    app = service_app(Settings(invitation=INVITATION))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as client:
        for path in ("/health", "/static/app.js", "/static/app.css", "/static/house/door.webp", "/static/card.png"):
            opened = await client.get(path)
            assert opened.status_code == 200
            assert opened.headers["x-robots-tag"] == "noindex"
        closed = await client.get("/")
        private(closed, 403)
        assert "<title>Yet to Come</title>" in closed.text
        assert "<h1>Yet to Come</h1>" in closed.text
        assert "The house opens by invitation." in closed.text
        assert "Judges: your link is in the submission." in closed.text
        for absent in ("<script", "Watch the film", "Read the code", "Noa Berg", "Give another errand"):
            assert absent not in closed.text
        for path in (
            "/r/unknown",
            "/r/unknown/",
            "/replay",
            "/anything",
            "/health/",
            "/static",
            "/static/",
            "/static/index.html",
            "/static/index.html/",
            "/static/INDEX.HTML",
            "/static//index.html",
            "/static/./index.html",
            "/static/%69ndex.html",
            "/st%61tic/index.html",
            "/static/%2e%2e/",
            "/static/house/%2e%2e/index.html",
            "/static/%2findex.html",
            "/static/%2e/index.html",
            "/invite/wrong-key",
            "/invite/%E2%98%83",
            LINK + "//",
            LINK + "%20",
            LINK + "/extra",
            LINK + "x",
        ):
            response = await client.get(path)
            private(response, 403)
            assert response.content == closed.content
            assert "wrong-key" not in str(response.headers)
        private(await client.head("/invite/wrong-key"), 403)
        private(await client.post(LINK), 403)

        for path in (
            "/api",
            "/api/",
            "/api/world",
            "//api/world",
            "/%61pi/world",
            "/api%2Fworld",
            "/api/world/",
            "/api/replay",
            "/api/runs/known",
            "/api/runs/known/book",
            "/api/runs/known/events",
            "/api/unknown",
        ):
            response = await client.get("http://local" + path)
            private(response, 403)
            assert response.json() == {"detail": DETAIL}
        for path in ("/api/runs", "/api/runs/id/choose", "/api/runs/id/look-again", "/api/runs/id/believe"):
            response = await client.post(path, content=b"x" * 10000)
            private(response, 403)
            assert response.json() == {"detail": DETAIL}


async def test_an_uninvited_post_never_starts_an_errand_or_spends_an_allowance() -> None:
    settings = Settings(database=":memory:", invitation=INVITATION, starts_per_day=1)
    async with house(settings) as (client, driver):
        with patch.object(driver, "start", wraps=driver.start) as start:
            refused = await client.post("/api/runs", json={"errand": "Dinner"})
            private(refused, 403)
            assert refused.json() == {"detail": DETAIL}
            start.assert_not_called()
        assert await driver.runs.starts_left() == 1
        await client.get(LINK)
        created = await client.post("/api/runs", json={"errand": "Dinner"})
        private(created, 201)
        run = await driver.wait(created.json()["run_id"])
        assert await driver.runs.starts_left() == 0
        stream = await client.get(f"/api/runs/{run.id}/events")
        private(stream, 200)
        assert "event: snapshot" in stream.text
        client.cookies.clear()
        with patch.object(driver.runs, "get_run", wraps=driver.runs.get_run) as read:
            found = await client.get("/r/" + run.id)
            missing = await client.get("/r/missing")
            private(found, 403)
            private(missing, 403)
            assert found.content == missing.content
            private(await client.get(f"/api/runs/{run.id}/events"), 403)
            private(await client.post(f"/api/runs/{run.id}/choose", json={"ghost": "past"}), 403)
            read.assert_not_called()


async def test_any_matching_invitation_cookie_opens_the_house() -> None:
    app = service_app(Settings(invitation=INVITATION))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as client:
        for fields in (
            [COOKIE + "; " + COOKIE],
            [COOKIE, COOKIE],
            ["ytc_invitation=no; " + COOKIE],
            [COOKIE + "; ytc_invitation=no"],
            [COOKIE, "ytc_invitation=no"],
            ["ytc_invitation=no", COOKIE],
            ["bad; " + COOKIE],
            [COOKIE + "; bad"],
            ['other="unfinished; ' + COOKIE],
            [COOKIE, "bad name=x"],
            [f'other=123;;\t ytc_invitation="{INVITATION}" \t; light=on'],
            ["ytc_invitation=no;" * 10_000 + COOKIE],
        ):
            private(await client.get("/", headers=[("cookie", field) for field in fields]), 200)


async def test_gate_compares_every_invitation_value_even_after_a_match() -> None:
    app = service_app(Settings(invitation=INVITATION))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as client:
        headers = [
            (b"cookie", b"other=\xfe; ytc_invitation=\xff; " + COOKIE.encode()),
            (b"cookie", b'ytc_invitation; ytc_invitation=; ytc_invitation="x=y"'),
        ]
        with patch.object(secrets, "compare_digest", wraps=secrets.compare_digest) as compare:
            private(await client.get("/", headers=headers), 200)
        assert compare.call_count == 4


async def test_only_a_complete_invitation_value_opens_the_house() -> None:
    app = service_app(Settings(invitation=INVITATION))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as client:
        for header in (
            f"other={INVITATION}; x{COOKIE}; ytc_invitation",
            "ytc_invitation=",
            'ytc_invitation=""',
            "ytc_invitation=bad",
            "ytc_invitation=bad; ytc_invitation=wrong",
            f"ytc_invitation=bad={INVITATION}",
            COOKIE + "=more",
            f'ytc_invitation="{INVITATION}',
            COOKIE + '"',
            f'ytc_invitation=""{INVITATION}""',
        ):
            private(await client.get("/", headers={"cookie": header}), 403)
        private(await client.get("/", headers=[(b"cookie", b"ytc_invitation=\xff")]), 403)
        private(await client.get("/", headers=[(b"cookie", COOKIE.encode() + b"\xa0")]), 403)


async def test_rotation_rejects_the_previous_link_and_cookie_and_allows_a_fresh_link() -> None:
    replacement = INVITATION[:-1] + "2"
    app = service_app(Settings(invitation=replacement))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://house.example") as client:
        client.cookies.set("ytc_invitation", INVITATION, domain="house.example", path="/")
        denied = await client.get("/api/world")
        assert denied.request.headers["cookie"] == COOKIE
        private(denied, 403)
        old = await client.get(LINK)
        private(old, 403)
        assert INVITATION not in str(old.headers)
        private(await client.get("/invite/" + replacement), 303)
        private(await client.get("/"), 200)


@pytest.mark.parametrize("invitation", ["", INVITATION])
async def test_no_invitation_or_explicit_public_access_has_no_gate(invitation: str) -> None:
    settings = Settings(database=":memory:", invitation=invitation, open_to_all=bool(invitation))
    async with house(settings) as (client, _):
        for path in ("/", "/static/index.html", "/api/world"):
            response = await client.get(path)
            assert response.status_code == 200
            assert "x-robots-tag" not in response.headers
        missing = await client.get(LINK)
        assert missing.status_code == 404
        assert "set-cookie" not in missing.headers
        assert "Anyone with your run link can read your letter." in (await client.get("/")).text


@pytest.mark.parametrize(("film", "code"), [(True, False), (False, True), (True, True)])
async def test_closed_page_links_and_shared_preview(*, film: bool, code: bool) -> None:
    settings = Settings(
        database=":memory:",
        invitation=INVITATION,
        public_url="https://house.example/",
        code_url="https://code.example/" if code else "",
        film_url="https://film.example/watch?v=1&t=2" if film else "",
    )
    async with house(settings) as (client, _):
        client.base_url = "https://house.example/"
        closed = (await client.get("/")).text
        assert ('href="https://film.example/watch?v=1&amp;t=2">Watch the film</a>' in closed) == film
        assert ('href="https://code.example/">Read the code</a>' in closed) == code
        assert ("Watch the film" in closed) == film
        assert ("Read the code" in closed) == code
        await client.get(LINK)
        home = (await client.get("/")).text
        assert "Anyone with an invitation and your run link can read your letter." in home
        assert "og:image" in closed
        assert "twitter:card" in closed
        preview = r'<meta (?:name="(?:description|twitter:card)"|property="og:.*?").*?>'
        assert re.findall(preview, closed) == re.findall(preview, home)
        nav = home.split('<nav aria-label="Project">')[1].split("</nav>")[0]
        assert ">Film</a>" in nav
        assert (await client.get("/api/world")).json()["links"].get("film", "") == settings.film_url


async def test_scripted_invitation_scene_prints_a_working_local_link(capsys: pytest.CaptureFixture[str]) -> None:
    from scripts import dev

    with patch.object(dev.uvicorn.Server, "serve"):
        await dev.serve(real=False, scene="invitation")
    link = re.search(r"http://127\.0\.0\.1:8000/invite/[\w-]{22,}", capsys.readouterr().out)
    assert link
    app = dev.scripted_app("invitation")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8000") as client:
        private(await client.get("/"), 403)
        private(await client.get(link[0]), 303)
        private(await client.get("/"), 200)
