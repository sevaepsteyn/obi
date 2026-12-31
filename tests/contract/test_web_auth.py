"""Feature 142 (US4): the web workspace's sign-in gate and cross-site refusal."""

from __future__ import annotations

import contextlib
import json
import threading
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest

from obi.core.config import ConfigError, Secret, _parse_web
from obi.web.auth import (
    COOKIE_NAME,
    FREE_ATTEMPTS,
    SESSION_TTL_S,
    WebAuth,
    is_cross_site,
)
from obi.web.server import create_server

PASSWORD = "correct horse battery"
DATA_ROUTES = (
    "/links.json", "/viewer.js", "/theme.css", "/voice.json", "/api/logs.json", "/api/watch.json",
    "/api/inventory.json", "/api/metrics.json", "/api/configs.json", "/api/router.json",
    "/api/phy.json", "/api/health.json", "/api/audit.json", "/api/radio.json",
    "/api/radio-clip.wav", "/api/dash.json", "/api/incidents.json", "/api/push.json",
    "/sw.js", "/push.js", "/not-a-route",
)  # fmt: skip


@pytest.fixture(scope="module")
def base(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    tmp = tmp_path_factory.mktemp("web-auth")
    export = tmp / "links.json"
    export.write_text(json.dumps({"generated_at": "x"}))
    server = create_server(
        bind="127.0.0.1", port=0, export_path=export, state_dir=tmp / "state",
        password=Secret(PASSWORD),
    )  # fmt: skip
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"https://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


def _client(base: str) -> httpx.Client:
    return httpx.Client(base_url=base, verify=False, timeout=5.0)


def _signed_in(base: str) -> httpx.Client:
    client = _client(base)
    assert client.post("/login", data={"password": PASSWORD}).status_code == 303
    return client


def test_nothing_but_login_and_liveness_without_sign_in(base: str) -> None:
    with _client(base) as client:
        assert client.get("/").headers["location"] == "/login"
        for path in DATA_ROUTES:
            assert client.get(path).status_code == 401, path
            assert client.head(path).status_code == 401, path
        for path in ("/api/tool", "/api/turn", "/api/incidents-seen", "/api/push"):
            assert client.post(path, json={"tool": "routeros_ping"}).status_code == 401
        assert client.get("/healthz").text == "ok"
        assert "password" in client.get("/login").text


def test_sign_in_opens_the_workspace(base: str) -> None:
    with _client(base) as client:
        response = client.post("/login", data={"password": PASSWORD})
        cookie = response.headers["set-cookie"]
        for attribute in ("HttpOnly", "Secure", "SameSite=Strict"):
            assert attribute in cookie
        assert PASSWORD not in cookie
        assert client.get("/links.json").status_code == 200
        assert client.get("/api/dash.json").status_code != 401


def test_wrong_password_and_forged_cookies_are_refused(base: str) -> None:
    with _client(base) as client:
        response = client.post("/login", data={"password": "nope"})
        assert response.status_code == 403 and "set-cookie" not in response.headers
        for value in ("", "9999999999.", "9999999999.deadbeef", "x.y", "²."):
            headers = {"Cookie": f"{COOKIE_NAME}={value}".encode()}
            assert client.get("/links.json", headers=headers).status_code == 401, value


def test_cross_site_posts_are_refused_even_signed_in(base: str) -> None:
    body = {"tool": "routeros_ping", "args": {}}
    with contextlib.closing(_signed_in(base)) as client:
        for headers in ({"Origin": "https://evil.example"}, {"Sec-Fetch-Site": "cross-site"}):
            assert client.post("/api/tool", json=body, headers=headers).status_code == 403
            login = client.post("/login", data={"password": PASSWORD}, headers=headers)
            assert login.status_code == 403
        assert client.post("/api/tool", json=body, headers={"Origin": base}).status_code == 200


def test_sign_in_survives_restart_and_dies_with_the_password(tmp_path: Path) -> None:
    now = [1_000_000.0]
    first = WebAuth(PASSWORD, tmp_path, clock=lambda: now[0])
    headers = {"Cookie": first.issue_cookie().split(";")[0]}
    assert first.allows(headers)
    assert WebAuth(PASSWORD, tmp_path, clock=lambda: now[0]).allows(headers)
    assert not WebAuth("another password", tmp_path, clock=lambda: now[0]).allows(headers)
    now[0] += SESSION_TTL_S + 1
    assert not first.allows(headers)
    assert (tmp_path / "auth-salt").stat().st_mode & 0o077 == 0


def test_repeated_wrong_passwords_are_slowed(tmp_path: Path) -> None:
    now = [0.0]
    auth = WebAuth(PASSWORD, tmp_path, clock=lambda: now[0])
    for _ in range(FREE_ATTEMPTS):
        assert not auth.check_password("guess")
    assert auth.lockout_s() > 0 and not auth.check_password(PASSWORD)
    now[0] += auth.lockout_s() + 0.1
    assert auth.check_password(PASSWORD) and auth.lockout_s() == 0


def test_without_a_password_there_is_no_sign_in_but_cross_site_is_refused(tmp_path: Path) -> None:
    assert WebAuth(None, tmp_path).allows({"Host": "192.0.2.1:8443"})
    export = tmp_path / "links.json"
    export.write_text(json.dumps({"generated_at": "x"}))
    server = create_server(bind="127.0.0.1", port=0, export_path=export, state_dir=tmp_path / "s")
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with _client(f"https://127.0.0.1:{server.server_address[1]}") as client:
            assert client.get("/").status_code == 200
            assert client.get("/links.json").status_code == 200
            evil = {"Origin": "https://evil.example"}
            assert client.post("/api/tool", json={}, headers=evil).status_code == 403
            assert client.post("/api/tool", json={}).status_code not in (401, 403)
    finally:
        server.shutdown()
        server.server_close()


def test_cross_site_rule() -> None:
    assert not is_cross_site({"Host": "a:1"})
    assert not is_cross_site({"Host": "a:1", "Origin": "https://a:1"})
    assert is_cross_site({"Host": "a:1", "Origin": "null"})


def test_password_config_is_validated_without_echo() -> None:
    assert _parse_web({"password": PASSWORD}).password == Secret(PASSWORD)
    assert _parse_web({}).password is None
    for bad in ("short", 12345678, ""):
        with pytest.raises(ConfigError) as error:
            _parse_web({"password": bad})
        assert "short" not in str(error.value)


def test_password_is_a_known_secret_for_the_audit_trail(tmp_path: Path) -> None:
    from obi.core.audit import _all_known_secrets
    from tests.fakes import watch_config

    config = watch_config(tmp_path)
    config.web.password = Secret(PASSWORD)
    assert PASSWORD in _all_known_secrets(config)


def test_a_phone_can_put_obi_on_its_home_screen(base: str) -> None:
    """166: fetched without the cookie; they hold a name, a colour and a picture."""

    with _client(base) as client:
        manifest = client.get("/manifest.webmanifest")
        assert manifest.headers["content-type"] == "application/manifest+json"
        for icon in manifest.json()["icons"]:
            assert client.get("/" + icon["src"]).content.startswith(b"\x89PNG")


@pytest.mark.parametrize(
    ("asked", "kept"),
    [("/?w=inc", "?w=inc"), ("/", ""), ("/?w=inc&x=1", ""), ("/?w=//evil", ""), ("/?next=/x", "")],
)
def test_sign_in_returns_to_the_page_asked_for(base: str, asked: str, kept: str) -> None:
    with _client(base) as client:
        login = client.get(asked).headers["location"]
        assert login == f"/login{kept}"
        assert f'action="{login}"' in client.get(login).text
        answer = client.post(login, data={"password": PASSWORD})
        assert answer.headers["location"] == f"/{kept}"
