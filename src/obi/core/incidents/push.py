"""Incident news on a phone through Web Push (feature 166).

Each device that signed up has its own cursor into the news the incident service stores, like a
reader's mark in the inbox. News of one incident arrives as one notification that replaces the
previous one, so sending again after an uncertain attempt does no harm. The text is encrypted for
the device (RFC 8291); the push service of the browser's maker carries it and cannot read it.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import struct
import threading
import time
from collections.abc import Callable
from datetime import tzinfo
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from obi.core.incidents import render
from obi.core.incidents.engine import MERGED
from obi.core.incidents.inbox import REMINDERS, _plain
from obi.core.incidents.sender import NOTIFY
from obi.core.incidents.store import Device, IncidentStore

logger = logging.getLogger("obi")

SECOND = 1_000_000
RETRY_FIRST_US, RETRY_MAX_US = 5 * SECOND, 300 * SECOND
KEEP_S = 24 * 3600  # how long the push service holds a message for a phone that is off
MAX_DEVICES = 50
#: More incidents than this at once arrive as one notification.
SUMMARY_OVER = 3
MAX_TEXT = 600

#: The browsers' push services. An address comes from a web request, so nothing else is contacted.
_SERVICES = re.compile(
    r"(?:fcm\.googleapis\.com|updates\.push\.services\.mozilla\.com"
    r"|[a-z0-9-]+\.push\.apple\.com|[a-z0-9-]+\.notify\.windows\.com)"
)


class PushError(ValueError):
    """A subscription that cannot be used."""


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _point(key: ec.EllipticCurvePublicKey) -> bytes:
    return key.public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )


def check_subscription(raw: Any) -> tuple[str, str, str]:
    """The endpoint and the device's two keys from a browser's subscription."""

    try:
        endpoint, keys = str(raw["endpoint"]), raw["keys"]
        p256dh, auth = str(keys["p256dh"]), str(keys["auth"])
        url = urlsplit(endpoint)
        known = url.scheme == "https" and _SERVICES.fullmatch(url.netloc) is not None
        ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), _unb64(p256dh))
        if len(_unb64(auth)) != 16 or len(endpoint) > 2000:
            raise ValueError
    except (KeyError, TypeError, ValueError) as exc:
        raise PushError("not a push subscription") from exc
    if not known:
        raise PushError(f"{url.netloc or 'that address'} is not a push service obi knows")
    return endpoint, p256dh, auth


def load_key(path: Path) -> ec.EllipticCurvePrivateKey:
    """obi's own signing key, created 0600 on first use. Devices are bound to it for good."""

    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        pem = ec.generate_private_key(ec.SECP256R1()).private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as handle:
            handle.write(pem)
        try:
            os.link(tmp, path)  # the first of two processes wins; never replaces a key
        except FileExistsError:
            pass
        finally:
            tmp.unlink()
    key = serialization.load_pem_private_key(path.read_bytes(), password=None)
    assert isinstance(key, ec.EllipticCurvePrivateKey)
    return key


def public_key(path: Path) -> str:
    return _b64(_point(load_key(path).public_key()))


def encrypt(
    text: bytes,
    p256dh: str,
    auth: str,
    *,
    salt: bytes | None = None,
    sender: ec.EllipticCurvePrivateKey | None = None,
) -> bytes:
    """One ``aes128gcm`` record that only the device can open (RFC 8291, RFC 8188)."""

    salt = salt or os.urandom(16)
    sender = sender or ec.generate_private_key(ec.SECP256R1())
    device = _unb64(p256dh)
    ours = _point(sender.public_key())
    shared = sender.exchange(
        ec.ECDH(), ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), device)
    )

    def derive(key: bytes, salt: bytes, info: bytes, length: int) -> bytes:
        return HKDF(algorithm=hashes.SHA256(), length=length, salt=salt, info=info).derive(key)

    secret = derive(shared, _unb64(auth), b"WebPush: info\0" + device + ours, 32)
    key = derive(secret, salt, b"Content-Encoding: aes128gcm\0", 16)
    nonce = derive(secret, salt, b"Content-Encoding: nonce\0", 12)
    sealed = AESGCM(key).encrypt(nonce, text + b"\x02", None)
    return salt + struct.pack(">IB", 4096, len(ours)) + ours + sealed


def authorization(key: ec.EllipticCurvePrivateKey, endpoint: str, contact: str, now_s: int) -> str:
    """The VAPID header: which server sends, and whom to contact about it (RFC 8292)."""

    url = urlsplit(endpoint)
    claims = {"aud": f"{url.scheme}://{url.netloc}", "exp": now_s + 12 * 3600, "sub": contact}
    signed = ".".join(
        _b64(json.dumps(part, separators=(",", ":")).encode())
        for part in ({"typ": "JWT", "alg": "ES256"}, claims)
    )
    r, s = decode_dss_signature(key.sign(signed.encode(), ec.ECDSA(hashes.SHA256())))
    token = f"{signed}.{_b64(r.to_bytes(32, 'big') + s.to_bytes(32, 'big'))}"
    return f"vapid t={token}, k={_b64(_point(key.public_key()))}"


Post = Callable[..., Any]


class Pusher:
    """Tells every device what it has not been told. One turn; :class:`PushWorker` repeats it."""

    def __init__(
        self, store: IncidentStore, key_path: Path, contact: str, tz: tzinfo,
        post: Post = httpx.post,
    ) -> None:  # fmt: skip
        self._store, self._key_path, self._contact = store, key_path, contact
        self._tz, self._post = tz, post
        self._waits: dict[str, tuple[int, int]] = {}  # device → (wait, not before)

    def turn(self, now_us: int) -> None:
        latest = self._store.newest_effect()
        for device in self._store.devices():
            wait, before = self._waits.get(device.id, (0, 0))
            if now_us < before:
                continue
            notes = self._notes(device)
            if not notes and device.cursor >= latest:
                continue
            for note in notes:
                error = self._send(device, note, now_us)
                if error == "gone":
                    logger.info("push device is gone", extra={"device": device.label})
                    self._store.remove_device(device.id)
                    break
                if error is not None:
                    wait = min(max(wait * 2, RETRY_FIRST_US), RETRY_MAX_US)
                    self._waits[device.id] = (wait, now_us + wait)
                    self._store.device_failed(device.id, error)
                    logger.warning(
                        "push not sent", extra={"device": device.label, "error": error}
                    )  # fmt: skip
                    break
            else:
                self._waits.pop(device.id, None)
                self._store.device_told(device.id, latest, now_us if notes else None)

    def _notes(self, device: Device) -> list[dict[str, str]]:
        notes = []
        if device.hello:
            notes.append(
                {"tag": "hello", "title": "obi", "body": "This device will be told of incidents."}
            )
        if self._store.paused:
            return notes
        news: dict[str, tuple[int, str, str]] = {}
        for name, at, kind, reason in self._store.news_after(device.cursor, NOTIFY):
            if reason not in REMINDERS:
                news[name] = (at, kind, reason)
        found = []
        for name, (at, kind, reason) in news.items():
            incident = self._store.incident(name)
            if incident is None or incident.state == MERGED:
                continue
            title, *details = _plain(
                render.opening(incident, self._store.recurrence(incident), self._tz)
            ).split("\n")[:-1]
            if kind == "reply":
                details.insert(0, _plain(render.reply(incident, reason, at, self._tz)))
            found.append({"tag": name, "title": title, "body": "\n".join(details)[:MAX_TEXT]})
        if len(found) > SUMMARY_OVER:
            body = "\n".join(n["title"] for n in found)[:MAX_TEXT]
            found = [{"tag": "several", "title": f"{len(found)} incidents", "body": body}]
        return notes + found

    def _send(self, device: Device, note: dict[str, str], now_us: int) -> str | None:
        """``None`` when the push service took it, ``gone`` when the device signed off."""

        try:
            key = load_key(self._key_path)
            answer = self._post(
                device.endpoint,
                content=encrypt(json.dumps(note).encode(), device.p256dh, device.auth),
                headers={
                    "Authorization": authorization(
                        key, device.endpoint, self._contact, now_us // SECOND
                    ),
                    "Content-Encoding": "aes128gcm",
                    "Content-Type": "application/octet-stream",
                    "TTL": str(KEEP_S),
                    "Urgency": "high",
                    "Topic": note["tag"],
                },
                timeout=10.0,
                follow_redirects=False,
            )
        except (httpx.HTTPError, OSError, ValueError, InvalidTag) as exc:
            return type(exc).__name__
        if answer.status_code in (404, 410):
            return "gone"
        if 200 <= answer.status_code < 300:
            return None
        return f"HTTP {answer.status_code} {answer.text[:120]}".strip()


class PushWorker:
    """Sends from a thread of its own: a slow push service never holds up recording."""

    def __init__(self, db_path: Path, key_path: Path, contact: str, tz: tzinfo) -> None:
        self._args = (key_path, contact, tz)
        self._db_path = db_path
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="incident-push", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=12)

    def _run(self) -> None:
        store = IncidentStore(self._db_path)
        try:
            pusher = Pusher(store, *self._args)
            while not self._stop.wait(2.0):
                try:
                    pusher.turn(int(time.time() * 1e6))
                except Exception as exc:  # noqa: BLE001 — one bad turn must not end the thread
                    logger.error("push turn failed", extra={"error": repr(exc)})
                    self._stop.wait(30.0)
        finally:
            store.close()
