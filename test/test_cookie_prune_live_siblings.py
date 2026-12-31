"""A sign-in on one port must not log out a live Crew on another port.

Every gateway on 127.0.0.1 shares one browser cookie jar. A hub page with
embedded panes holds its live siblings' ``mc_token_<port>`` /
``mc_refresh_<port>`` cookies there, and other localhost apps add their own.
Only Kiro Crew's cookies count toward the prune threshold; expired ones go
first, then whole ports longest-unissued first, and a port issued within the
session lifetime stays even when the projected Cookie header exceeds the proxy budget.
"""

from __future__ import annotations

import base64
import json
import time
from http.cookies import SimpleCookie
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx
import pytest
from aiohttp import web
from aiohttp.test_utils import make_mocked_request
from token_auth_helpers import (  # noqa: F401 -- the autouse fixture registers by import
    _make_request,
    _ok_handler,
    clear_nonces,
)
from yarl import URL

from kiro_crew.dashboard import page_files
from kiro_crew.dashboard import refresh_tokens as rt
from kiro_crew.dashboard.handlers import auth_refresh as h
from kiro_crew.dashboard.token_auth import generate_token, token_auth_middleware
from kiro_crew.platform import current_context

PORT = 7777
LIVE = (5476, 17779)
# Oldest first: the order they must be dropped in.
DEAD = (6821, 6822, 6823)
HOUR = 3600.0


@pytest.fixture(autouse=True)
def _isolated_refresh_state(tmp_path: Path, _floor_monkeypatch: pytest.MonkeyPatch) -> None:
    _floor_monkeypatch.setattr(
        rt, "_state_singleton", rt.RefreshStateManager(tmp_path / "chains.json")
    )
    _floor_monkeypatch.setattr(
        page_files, "_DIST_INDEX", Path(__file__).parents[1] / "website/index.html"
    )
    _floor_monkeypatch.setattr(page_files, "_INDEX_HTML_CACHE", None)


def _foreign_token(iat: float, size: int = 600, session_exp: float | None = None) -> str:
    """A token another gateway signed: readable payload, signature this one cannot check."""
    claims: dict[str, object] = {"sub": "alice", "iat": iat, "pad": "p" * size}
    if session_exp is not None:
        claims["session_exp"] = session_exp
    payload = json.dumps(claims).encode()
    return base64.urlsafe_b64encode(payload).rstrip(b"=").decode() + ".c2lnbmVkLWVsc2V3aGVyZQ"


def _pair(port: int, iat: float, size: int = 600) -> dict[str, str]:
    token = _foreign_token(iat, size)
    return {f"mc_token_{port}": token, f"mc_refresh_{port}": token}


def _jar() -> dict[str, str]:
    """Two live siblings issued a minute ago, three ports dead for days: over 6 KiB."""
    now = time.time()
    jar: dict[str, str] = {}
    for port in LIVE:
        jar |= _pair(port, now - 60)
    for age, port in enumerate(DEAD):
        jar |= _pair(port, now - (100 - age) * HOUR)
    assert rt._crew_cookie_bytes(jar) > rt.COOKIE_JAR_PRUNE_THRESHOLD_BYTES
    return jar


def _header(cookies: dict[str, str]) -> str:
    return "; ".join(f"{name}={value}" for name, value in cookies.items())


async def _sign_in(
    cookies: dict[str, str], *, path: str = "/", raw_header: str | None = None, prefix: str = ""
) -> web.StreamResponse:
    req = _make_request(
        path=path,
        query={"token": generate_token("alice")},
        cookies=cookies,
        headers={
            "Host": f"localhost:{PORT}",
            "Cookie": _header(cookies) if raw_header is None else raw_header,
        },
    )
    app_get = req.app.get
    req.app.get = lambda key, *default: (
        f"http://localhost:{PORT}{prefix}" if key == "dashboard_url" else app_get(key, *default)
    )
    resp = await token_auth_middleware()(req, _ok_handler)
    assert resp.status == 200
    return resp


def _refresh_trim(
    cookies: dict[str, str],
    *,
    replacement: dict[str, str] | None = None,
    raw_header: str | None = None,
) -> web.Response:
    app = web.Application()
    app["port"] = PORT
    transport = MagicMock()
    transport.get_extra_info = lambda key, default=None: default
    request = make_mocked_request(
        "POST",
        "/api/auth/refresh",
        headers={
            "Host": f"localhost:{PORT}",
            "Cookie": _header(cookies) if raw_header is None else raw_header,
        },
        app=app,
        transport=transport,
    )
    resp = web.json_response({})
    for name, value in (replacement or {}).items():
        resp.set_cookie(name, value, max_age=3600)
    h._expire_foreign_port_cookies(resp, request)
    return resp


def _expired(resp: web.StreamResponse) -> set[str]:
    return {name for name, morsel in resp.cookies.items() if morsel["max-age"] == "0"}


def _ports(names: set[str]) -> set[int]:
    return {int(name.rsplit("_", 1)[1]) for name in names}


def _left(jar: dict[str, str], expired: set[str]) -> dict[str, str]:
    return {name: value for name, value in jar.items() if name not in expired}


async def _browser_exchange(
    jar: dict[str, str], *, prefix: str = "", link: str = ""
) -> tuple[web.StreamResponse, web.StreamResponse]:
    """Send the path-matching cookies at each step of a dashboard navigation."""
    link = link or generate_token("alice")
    middleware = token_auth_middleware(spa_shell_handler=page_files.index)
    origin = URL(f"http://localhost:{PORT}")
    browser = httpx.Cookies()

    def receive(cookies: SimpleCookie, url: URL) -> None:
        fields = [("Set-Cookie", morsel.OutputString()) for morsel in cookies.values()]
        browser.extract_cookies(
            httpx.Response(200, headers=fields, request=httpx.Request("GET", str(url)))
        )

    seed = SimpleCookie()
    for name, value in jar.items():
        seed[name] = value
        seed[name]["path"] = prefix + "/api/auth" if name.startswith("mc_refresh_") else "/"
    receive(seed, origin)
    app = web.Application()
    app["dashboard_url"] = str(origin) + prefix
    app["port"] = PORT
    for path in ("/", "/api/auth/me"):
        url = origin.with_path(prefix + path)
        wire = httpx.Request("GET", str(url), cookies=browser).headers.get("Cookie", "")
        size = len(wire.encode())
        assert size <= 8190, f"proxy refuses a {size}-byte Cookie field before the gateway sees it"
        headers = {"Host": f"localhost:{PORT}", "Cookie": wire}
        if path == "/":
            headers["Accept"] = "text/html"
        query = {"token": link} if path == "/" else {"token": link, "exchange": "1"}
        target = str(URL(path).with_query(query))
        req = make_mocked_request("GET", target, headers=headers, app=app)
        response = await middleware(req, page_files.index if path == "/" else h.api_auth_me)
        assert response.status == 200
        receive(response.cookies, url)
        if path == "/":
            page = response
    jar.clear()
    jar.update(browser.items())
    return page, response


@pytest.mark.asyncio
@pytest.mark.parametrize("prefix", ["", "/crew"])
async def test_page_sign_in_prunes_refresh_only_sibling_before_header_overflows(
    prefix: str,
) -> None:
    name = f"mc_refresh_{DEAD[0]}"
    jar = {"app_a": "a" * 3700, "app_b": "b" * 3700, name: _foreign_token(1000, 230)}
    page, exchange = await _browser_exchange(jar, prefix=prefix)
    assert not page.cookies
    assert page.headers["Referrer-Policy"] == "no-referrer"
    assert json.loads(exchange.text)["token_accepted"] is True
    assert exchange.cookies[name]["max-age"] == "0"
    assert exchange.cookies[name]["path"] == prefix + "/api/auth"
    assert exchange.cookies[f"mc_refresh_{PORT}"]["path"] == prefix + "/api/auth"
    assert f"mc_token_{PORT}" in jar
    assert len(_header(jar)) <= 8190


@pytest.mark.asyncio
async def test_page_sign_in_keeps_recent_access_only_sibling_when_pair_fits() -> None:
    name = f"mc_token_{LIVE[0]}"
    jar = {"app_a": "a" * 3510, "app_b": "b" * 3510, name: _foreign_token(time.time(), 180)}
    page, exchange = await _browser_exchange(jar)
    assert name not in _expired(page) | _expired(exchange)
    assert {name, f"mc_token_{PORT}", f"mc_refresh_{PORT}"} <= jar.keys()
    assert len(_header(jar)) <= 8190


@pytest.mark.asyncio
async def test_scoped_completion_opens_the_link_challenge_once() -> None:
    link = generate_token("alice", extra={"channel": "C1", "thread_ts": "1.2"})
    with (
        patch.object(type(current_context().dashboard), "on_token_consumed") as consumed,
        patch("kiro_crew.dashboard.token_auth.bind_token_peer") as bind,
        patch("kiro_crew.apps.pane_ports.note_pane_request") as pane,
    ):
        await _browser_exchange({}, link=link)
    assert bind.call_count == pane.await_count == 1
    consumed.assert_called_once()
    assert consumed.call_args.args[:2] == ("alice", "C1")


@pytest.mark.asyncio
async def test_signing_in_on_one_port_keeps_live_siblings_and_drops_dead_ports() -> None:
    jar = _jar()
    expired = _expired(await _sign_in(jar)) - {"mc_token"}
    assert _ports(expired) == {DEAD[0], DEAD[1]}
    assert rt._crew_cookie_bytes(_left(jar, expired)) <= rt.COOKIE_JAR_PRUNE_THRESHOLD_BYTES


def test_a_refresh_keeps_live_siblings_and_drops_dead_ports_oldest_first() -> None:
    jar = _jar()
    expired = _expired(_refresh_trim(jar))
    assert expired == {f"mc_{kind}_{port}" for kind in ("token", "refresh") for port in DEAD[:2]}
    assert rt._crew_cookie_bytes(_left(jar, expired)) <= rt.COOKIE_JAR_PRUNE_THRESHOLD_BYTES


def test_two_live_ports_beside_another_apps_cookies_keep_both_pairs() -> None:
    now = time.time()
    jar = (
        _pair(LIVE[0], now - 120, 120)
        | _pair(LIVE[1], now - 60, 120)
        | {"other_app": "o" * (6 * 1024)}
    )
    assert rt.prunable_foreign_port_cookies(jar, PORT) == []


def test_another_apps_cookies_never_cause_a_deletion_while_the_header_fits() -> None:
    jar = _pair(DEAD[0], time.time() - 100 * HOUR, 120) | {"other_app": "o" * (6 * 1024)}
    assert rt._crew_cookie_bytes(jar) <= rt.COOKIE_JAR_PRUNE_THRESHOLD_BYTES
    assert rt.prunable_foreign_port_cookies(jar, PORT) == []


def test_recent_sibling_survives_another_apps_large_header() -> None:
    now = int(time.time())
    jar = {
        "other_app": "a" * 7300,
        "mc_token_7777": _foreign_token(now - 60, 320),
        "mc_token_7790": _foreign_token(now - 600, 320),
    }
    assert len(_header(jar)) > rt.COOKIE_JAR_HARD_LIMIT_BYTES
    assert len(_header(_left(jar, {"mc_token_7790"}))) < rt.COOKIE_JAR_HARD_LIMIT_BYTES
    assert rt.prunable_foreign_port_cookies(jar, PORT) == []


def test_a_jar_of_recent_ports_alone_is_left_alone() -> None:
    now = time.time()
    jar = _pair(LIVE[0], now - 120, 1200) | _pair(LIVE[1], now - 60, 1200)
    assert rt._crew_cookie_bytes(jar) > rt.COOKIE_JAR_PRUNE_THRESHOLD_BYTES
    assert rt.prunable_foreign_port_cookies(jar, PORT) == []


def test_twenty_old_ports_are_pruned_and_a_recent_one_stays() -> None:
    now = time.time()
    old = range(6000, 6020)
    jar = _pair(LIVE[0], now - 60)
    for age, port in enumerate(old):
        jar |= _pair(port, now - (100 - age) * HOUR)
    expired = {name for name, _path in rt.prunable_foreign_port_cookies(jar, PORT)}
    assert LIVE[0] not in _ports(expired)
    assert _ports(expired) == set(old[: len(_ports(expired))])
    assert rt._crew_cookie_bytes(_left(jar, expired)) <= rt.COOKIE_JAR_PRUNE_THRESHOLD_BYTES
    last = f"_{old[len(_ports(expired)) - 1]}"
    assert (
        rt._crew_cookie_bytes(_left(jar, {n for n in expired if not n.endswith(last)}))
        > rt.COOKIE_JAR_PRUNE_THRESHOLD_BYTES
    )


def test_an_expired_token_is_pruned_even_on_a_recent_port() -> None:
    now = time.time()
    lapsed = _foreign_token(now - 60, session_exp=now - 1)
    jar = _pair(LIVE[0], now - 60, 1990) | {f"mc_token_{LIVE[1]}": lapsed}
    jar[f"mc_refresh_{LIVE[1]}"] = _foreign_token(now - 48 * HOUR, session_exp=now + HOUR)
    assert rt.prunable_foreign_port_cookies(jar, PORT) == [(f"mc_token_{LIVE[1]}", "/")]


def test_all_recent_ports_stay_above_both_limits() -> None:
    now = time.time()
    recent = range(8000, 8020)
    jar: dict[str, str] = {}
    for age, port in enumerate(recent):
        jar |= _pair(port, now - (100 - age) * 60, 1000)
    assert rt._crew_cookie_bytes(jar) > rt.COOKIE_JAR_HARD_LIMIT_BYTES
    assert rt.prunable_foreign_port_cookies(jar, PORT) == []


def test_a_cookie_with_no_readable_issue_time_goes_first() -> None:
    now = time.time()
    jar = _pair(LIVE[0], now - 60, 1930) | {"mc_token_9999": "not-a-token" * 90}
    assert rt.prunable_foreign_port_cookies(jar, PORT) == [("mc_token_9999", "/")]


def test_a_small_jar_is_left_alone() -> None:
    assert rt.prunable_foreign_port_cookies(_pair(DEAD[0], 0.0, 10), PORT) == []


def test_near_limit_whole_header_trims_only_the_oldest_foreign_pair() -> None:
    oldest = _pair(DEAD[0], 1000, 120)
    newer = _pair(DEAD[1], 2000, 120)
    apps = {"other_app_a": "a" * 3530, "other_app_b": "b" * 3530}
    jar = newer | apps | oldest
    replacement = _pair(PORT, int(time.time()), 100)
    assert len(_header(jar)) <= 8190 < len(_header(jar | replacement))
    assert len(_header(newer | apps | replacement)) <= 8190
    assert rt._crew_cookie_bytes(jar) <= rt.COOKIE_JAR_PRUNE_THRESHOLD_BYTES
    assert _expired(_refresh_trim(jar, replacement=replacement)) == set(oldest)


@pytest.mark.asyncio
async def test_page_fallback_prunes_until_the_scoped_header_fits() -> None:
    issued = int(time.time())
    pairs = [_pair(8100 + i, issued - age * HOUR, 140) for i, age in enumerate((72, 48, 24, 1))]
    jar = {"app_a": "a" * 3060, "app_b": "b" * 3060}
    for pair in pairs:
        jar.update(pair)
    page = {k: v for k, v in jar.items() if not k.startswith("mc_refresh_")}
    assert len(_header(page)) < 8190 < len(_header(jar))
    response = await _sign_in(page)
    removed = _expired(response) - {"mc_token"}
    current = {k: m.value for k, m in response.cookies.items() if k not in _expired(response)}
    assert len(_header(page | current)) <= 8190
    assert removed
    assert len(_header(_left(jar, removed) | current)) <= 8190
    assert len(_header(_left(jar, removed) | current | pairs[0])) > 8190
    assert not (removed & pairs[-1].keys())


@pytest.mark.asyncio
@pytest.mark.parametrize("prefix", ["", "/crew"])
async def test_page_eviction_expires_the_hidden_partner_at_its_own_path(prefix: str) -> None:
    pair = _pair(DEAD[0], 1000, 460)
    access, refresh = pair
    page = {"app_a": "a" * 3550, "app_b": "b" * 3550, access: pair[access]}
    response = await _sign_in(page, prefix=prefix)
    assert access in _expired(response)
    assert refresh in _expired(response)
    assert response.cookies[access]["path"] == "/"
    assert response.cookies[refresh]["path"] == prefix + "/api/auth"


@pytest.mark.asyncio
async def test_page_sign_in_budgets_for_path_scoped_refresh_cookies() -> None:
    issued = int(time.time())
    oldest = _pair(8003, issued - 48 * HOUR, 660)
    jar = _pair(8000, issued, 660) | _pair(8001, issued - 60, 660)
    jar |= _pair(8002, issued - 120, 660) | oldest
    page, response = await _browser_exchange(jar)
    assert not page.cookies
    assert _expired(response) - {"mc_token"} == set(oldest)
    assert response.cookies["mc_refresh_8003"]["path"] == "/api/auth"


def test_rotation_keeps_recent_ports_when_the_replacement_exceeds_the_proxy_budget() -> None:
    issued = int(time.time())
    current = _pair(PORT, issued - 180, 930)
    jar = current | _pair(LIVE[0], issued - 60, 930) | _pair(LIVE[1], issued - 120, 930)
    replacement = _pair(PORT, issued, 1120)
    assert len(_header(jar)) < 8190 < len(_header(jar | replacement))
    assert not _expired(_refresh_trim(jar, replacement=replacement))


def test_non_numeric_cookie_names_do_not_count_toward_the_crew_threshold() -> None:
    idle = _pair(DEAD[0], 1000, 120)
    lookalikes = {"mc_token_primary": "a" * 3100, "mc_refresh_app_123": "b" * 3100}
    jar = idle | lookalikes
    replacement = _pair(PORT, int(time.time()), 100)
    assert rt._crew_cookie_bytes(jar) <= rt.COOKIE_JAR_PRUNE_THRESHOLD_BYTES
    assert _expired(_refresh_trim(jar, replacement=replacement)) == set()
    crowded = jar | {"another_app": "c" * 1270}
    assert len(_header(crowded)) <= 8190 < len(_header(crowded | replacement))
    assert _expired(_refresh_trim(crowded, replacement=replacement)) == set(idle)


def test_other_apps_over_the_proxy_limit_keep_both_recent_siblings() -> None:
    issued = int(time.time())
    siblings = _pair(LIVE[0], issued - 120, 120) | _pair(LIVE[1], issued - 60, 120)
    apps = {"app_a": "a" * 3000, "app_b": "b" * 3000, "app_c": "c" * 2400}
    assert len(_header(apps)) > 8190
    assert _expired(_refresh_trim(apps | siblings)) == set()


def test_refresh_replacing_a_visible_pair_keeps_a_header_that_fits() -> None:
    issued = int(time.time())
    current = _pair(PORT, issued - 60, 300)
    sibling = _pair(LIVE[0], issued - 120, 300)
    jar = {"app_a": "a" * 3000, "app_b": "b" * 2800} | current | sibling
    replacement = _pair(PORT, issued, 300)
    assert 7614 < len(_header(jar)) <= 8190
    assert len(_header(jar | replacement)) <= 8190
    assert _expired(_refresh_trim(jar, replacement=replacement)) == set()


def test_refresh_budgets_the_full_size_of_a_large_replacement_pair() -> None:
    issued = int(time.time())
    sibling = _pair(DEAD[0], issued - 48 * HOUR, 500)
    jar = {"app_a": "a" * 2700, "app_b": "b" * 2700} | sibling
    replacement = _pair(PORT, issued, 650)
    assert len(_header(jar)) < 7614
    assert len(_header(jar | replacement)) > 8190
    assert len(_header(_left(jar, set(sibling)) | replacement)) <= 8190
    assert _expired(_refresh_trim(jar, replacement=replacement)) == set(sibling)


@pytest.mark.asyncio
async def test_page_allows_for_a_refresh_cookie_whose_access_cookie_has_expired() -> None:
    minted = await _sign_in({})
    current = {
        name: minted.cookies[name].value for name in (f"mc_token_{PORT}", f"mc_refresh_{PORT}")
    }
    issued = int(time.time())
    sibling = _pair(LIVE[0], issued, 220)
    orphan = {f"mc_refresh_{DEAD[0]}": _foreign_token(issued - 48 * HOUR, 220)}
    jar = sibling | {"app_a": "a" * 3000, "app_b": ""}
    jar["app_b"] = "b" * (8060 - len(_header(jar | current)))
    assert len(_header(jar | current | orphan)) > 8190
    visible = _left(jar, {f"mc_refresh_{LIVE[0]}"})
    assert len(_header(visible)) < len(_header(jar | orphan)) <= 8190
    assert _expired(await _sign_in(jar, path="/api/auth/me")) == {"mc_token"}
    jar.update(orphan)
    page, exchange = await _browser_exchange(jar)
    assert not page.cookies
    assert _expired(exchange) - {"mc_token"} == set(orphan)
    assert len(_header(jar)) <= 8190


@pytest.mark.asyncio
@pytest.mark.parametrize("exchange", ["refresh", "sign-in"])
async def test_repeated_cookie_names_count_toward_the_wire_limit(exchange: str) -> None:
    sibling = _pair(DEAD[0], int(time.time()) - 48 * HOUR, 400)
    parsed = {"app": "a" * 3100, "prefs": "p" * 2400} | sibling
    raw = "app=" + "b" * 1600 + "; " + _header(parsed)
    assert len(_header(parsed)) < 7614 < 8190 < len(raw)
    if exchange == "refresh":
        expired = _expired(_refresh_trim(parsed, raw_header=raw))
    else:
        expired = _expired(await _sign_in(parsed, path="/api/auth/me", raw_header=raw)) - {
            "mc_token"
        }
    assert expired == set(sibling)
