"""Feature 166: phones are told once per change, privately, and never at an unknown address."""

from __future__ import annotations

import base64
import json
import stat
import threading
from collections.abc import Iterator
from datetime import UTC
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from typer.testing import CliRunner

from obi.cli.main import app
from obi.core.config import ConfigError, load_config
from obi.core.incidents import push
from obi.core.incidents.engine import SECOND
from obi.core.incidents.push import Pusher, PushError, check_subscription, encrypt
from obi.core.incidents.store import IncidentStore
from obi.web.server import create_server
from tests.unit.incidents.test_incident_service import World, _config


def _raw(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _hkdf(key: bytes, salt: bytes, info: bytes, length: int) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=length, salt=salt, info=info).derive(key)


class Phone:
    """A device and its push service: opens what it gets, as the browser would."""

    def __init__(self, name: str = "a", host: str = "web.push.apple.com") -> None:
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.auth = b"0123456789abcdef"
        self.public = push._point(self.key.public_key())
        self.endpoint = f"https://{host}/{name}"
        self.got: list[dict[str, str]] = []

    @property
    def subscription(self) -> dict[str, Any]:
        keys = {"p256dh": push._b64(self.public), "auth": push._b64(self.auth)}
        return {"endpoint": self.endpoint, "expirationTime": None, "keys": keys}

    def open(self, body: bytes) -> dict[str, str]:
        salt, sender, sealed = body[:16], body[21:86], body[86:]
        shared = self.key.exchange(
            ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), sender)
        )
        secret = _hkdf(shared, self.auth, b"WebPush: info\0" + self.public + sender, 32)
        text = AESGCM(_hkdf(secret, salt, b"Content-Encoding: aes128gcm\0", 16)).decrypt(
            _hkdf(secret, salt, b"Content-Encoding: nonce\0", 12), sealed, None
        )
        assert text.endswith(b"\x02")
        note: dict[str, str] = json.loads(text[:-1])
        return note


class Service:
    """The push services of every phone. ``status`` is their answer; an exception is raised."""

    def __init__(self, *phones: Phone) -> None:
        self.phones = {p.endpoint: p for p in phones}
        self.status: dict[str, Any] = {}
        self.calls = 0
        self.headers: dict[str, str] = {}

    def __call__(self, url: str, *, content: bytes, headers: dict[str, str], **_: Any) -> Any:
        self.calls += 1
        self.headers = headers
        answer = self.status.get(url, 201)
        if isinstance(answer, Exception):
            raise answer
        if answer < 300:
            self.phones[url].got.append(self.phones[url].open(content))
        return SimpleNamespace(status_code=answer, text="reason")


class Setup:
    def __init__(self, tmp_path: Path, *phones: Phone) -> None:
        self.world = World(tmp_path)
        self.world.run(60)
        self.store = IncidentStore(self.world.path)
        self.service = Service(*phones)
        self.key = tmp_path / "push-key.pem"
        self.pusher = Pusher(self.store, self.key, "https://obi.example.net", UTC, self.service)
        for n, phone in enumerate(phones):
            self.add(f"d{n}", phone)

    def add(self, name: str, phone: Phone) -> None:
        keys = check_subscription(phone.subscription)
        self.store.add_device(name, "shared", name, keys, self.world.now)

    def turn(self, after_s: int = 0) -> None:
        self.world.now += after_s * SECOND
        self.pusher.turn(self.world.now)


def test_the_encryption_is_the_standards_own_example() -> None:
    """RFC 8291, appendix A."""

    secret = int.from_bytes(_raw("yfWPiYE-n46HLnH0KqZOF1fJJU3MYrct3AELtAQ-oRw"), "big")
    sealed = encrypt(
        b"When I grow up, I want to be a watermelon",
        "BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcxaOzi6-AYWXvTBHm4bjyPjs7Vd8pZGH6SRpkNtoIAiw4",
        "BTBZMqHH6r4Tts7J_aSIgg",
        salt=_raw("DGv6ra1nlYgDCS1FRnbzlw"),
        sender=ec.derive_private_key(secret, ec.SECP256R1()),
    )
    assert sealed == _raw(
        "DGv6ra1nlYgDCS1FRnbzlwAAEABBBP4z9KsN6nGRTbVYI_c7VJSPQTBtkgcy27ml"
        "mlMoZIIgDll6e3vCYLocInmYWAmS6TlzAC8wEqKK6PBru3jl7A_yl95bQpu6cVPT"
        "pK4Mqgkf1CXztLVBSt2Ks3oZwbuwXPXLWyouBWLVWGNWQexSgSxsj_Qulcy4a-fN"
    )


def test_a_phone_hears_of_each_change_once(tmp_path: Path) -> None:
    phone = Phone()
    setup = Setup(tmp_path, phone)
    setup.turn()
    assert [n["tag"] for n in phone.got] == ["hello"]
    setup.world.relay_dies(setup.world.live)
    setup.world.run(180)
    setup.turn()
    setup.turn(60)
    (_, note) = phone.got
    assert note["title"].startswith("relay is down since ")
    assert "Cut off behind it: alpha, bravo" in note["body"]
    setup.world.relay_returns(setup.world.live)
    setup.world.run(3600)
    setup.turn()
    assert len(phone.got) == 3 and phone.got[2]["tag"] == note["tag"]
    assert phone.got[2]["title"].startswith("relay was down ")
    assert phone.got[2]["body"].startswith("Back after ")


def test_the_push_service_can_check_who_sends(tmp_path: Path) -> None:
    setup = Setup(tmp_path, Phone())
    setup.turn()
    assert stat.S_IMODE(setup.key.stat().st_mode) == 0o600
    token, key = setup.service.headers["Authorization"].removeprefix("vapid t=").split(", k=")
    assert key == push.public_key(setup.key)
    head, claims, signature = token.split(".")
    raw = _raw(signature)
    ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), _raw(key)).verify(
        encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big")),
        f"{head}.{claims}".encode(),
        ec.ECDSA(hashes.SHA256()),
    )
    said = json.loads(_raw(claims))
    assert (said["aud"], said["sub"]) == ("https://web.push.apple.com", "https://obi.example.net")
    assert 0 < said["exp"] - setup.world.now // SECOND <= 24 * 3600


def test_trouble_with_one_phone_does_not_touch_the_others(tmp_path: Path) -> None:
    good, bad, gone = Phone("good"), Phone("bad"), Phone("gone")
    setup = Setup(tmp_path, bad, gone, good)
    setup.service.status = {bad.endpoint: httpx.ConnectTimeout("slow"), gone.endpoint: 410}
    setup.turn()
    assert len(good.got) == 1 and [d.label for d in setup.store.devices()] == ["d0", "d2"]
    calls = setup.service.calls
    setup.turn(1)
    assert setup.service.calls == calls  # it waits before trying the bad one again
    assert setup.store.devices()[0].error == "ConnectTimeout"
    setup.world.relay_dies(setup.world.live)
    setup.world.run(180)
    setup.service.status = {bad.endpoint: 500}
    setup.turn()
    setup.service.status = {}
    setup.turn(400)
    assert [n["tag"] for n in bad.got] == [n["tag"] for n in good.got] == ["hello", "INC-0001"]
    assert setup.store.devices()[0].error is None


def test_many_at_once_are_one_message_and_a_pause_is_silence(tmp_path: Path) -> None:
    phone = Phone()
    setup = Setup(tmp_path, phone)
    setup.turn()
    names = ["cedar-gw", "delta-gw", "alpha-gw", "bravo-gw", "relay-gw"]
    for name in names:
        setup.world.down[name] = setup.world.now
        setup.world.run(180)
    setup.world.run(600)
    setup.turn()
    assert len(setup.world.incidents) > push.SUMMARY_OVER
    assert [n["tag"] for n in phone.got] == ["hello", "several"]
    setup.store.pause(True)
    setup.world.down = {}
    setup.world.run(3600)
    before = len(phone.got)
    setup.turn()
    setup.store.pause(False)
    setup.turn()
    assert len(phone.got) == before


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://web.push.apple.com/x", "https://10.0.0.1/x", "https://web.push.apple.com.evil.net/x",
        "https://user" "@web.push.apple.com/x", "https://web.push.apple.com:8443/x",
        "file:///etc", "",
    ],
)  # fmt: skip
def test_only_known_push_services_are_contacted(endpoint: str) -> None:
    with pytest.raises(PushError):
        check_subscription({**Phone().subscription, "endpoint": endpoint})


@pytest.mark.parametrize("raw", [None, [], {}, {"endpoint": "https://fcm.googleapis.com/x"},
    {"endpoint": "https://fcm.googleapis.com/x", "keys": {"p256dh": "AAAA", "auth": "AAAA"}},
])  # fmt: skip
def test_nonsense_is_not_a_subscription(raw: Any) -> None:
    with pytest.raises(PushError):
        check_subscription(raw)


# --- the web and the command ---------------------------------------------------------------------


def _push_config(tmp_path: Path, contact: str = "https://obi.example.net") -> Path:
    return _config(
        tmp_path,
        f'[incidents]\nhome_site = "hub"\ndb_path = "{tmp_path}/incidents.db"\n'
        f'[incidents.push]\ncontact = "{contact}"\n',
    )


@pytest.fixture
def web(tmp_path: Path) -> Iterator[str]:
    server = create_server(
        bind="127.0.0.1", port=0, export_path=tmp_path / "links.json",
        state_dir=tmp_path / "web", configs_app_config=load_config(_push_config(tmp_path)),
    )  # fmt: skip
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"https://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


def test_a_browser_signs_up_and_off(web: str, tmp_path: Path) -> None:
    listing = ["incidents", "devices", "--scope", str(tmp_path / "config.toml")]
    with httpx.Client(base_url=web, verify=False, timeout=5.0) as client:
        offer = client.get("/api/push.json").json()
        assert offer == {"enabled": True, "key": push.public_key(tmp_path / "push-key.pem")}
        wish = {"subscription": Phone().subscription, "label": "iPhone\x1b[2J, Safari"}
        assert client.post("/api/push", json=wish).status_code == 200
        assert client.post("/api/push", json=wish).status_code == 200
        (device,) = IncidentStore(tmp_path / "incidents.db").devices()
        assert device.hello and device.label == "iPhone[2J, Safari"
        shown = CliRunner().invoke(app, [*listing, "--test"])
        assert device.id in shown.output and "not told yet" in shown.output
        for bad in ([], {}, {"subscription": {"endpoint": "https://10.0.0.1/"}}):
            assert client.post("/api/push", json=bad).status_code == 400
        assert client.post("/api/push", json={**wish, "on": False}).status_code == 200
        assert "No devices" in CliRunner().invoke(app, listing).output
        assert client.post("/api/push.json").status_code == 405
        assert client.get("/sw.js").headers["content-type"].startswith("text/javascript")


@pytest.mark.parametrize("contact", ["", "obi.example.net", "http://obi.example.net", "mailto:"])
def test_a_contact_address_is_required(tmp_path: Path, contact: str) -> None:
    with pytest.raises(ConfigError, match="incidents.push"):
        load_config(_push_config(tmp_path, contact))
