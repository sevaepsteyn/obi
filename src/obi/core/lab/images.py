"""MikroTik's virtual router images and upgrade packages: download once, verify, keep.

x86 only: the ARM virtual router loses its routing config in any upgrade (feature 158), and costs
more to emulate.


The only network access the lab makes, from this process and never from a lab router.
"""

from __future__ import annotations

import hashlib
import io
import os
import re
import zipfile
from pathlib import Path

import httpx

_BASE = "https://download.mikrotik.com/routeros"
_VERSION_RE = re.compile(r"\d+\.\d+(?:\.\d+)?(?:(?:beta|rc)\d+)?")


class ImageError(Exception):
    """The image cannot be had; the message says what to do."""


def cache_dir() -> Path:
    base = os.environ.get("XDG_CACHE_HOME") or os.path.join(Path.home(), ".cache")
    return Path(base) / "obi" / "chr"


def clean_version(text: str) -> str:
    match = _VERSION_RE.match(text.strip())
    if match is None:
        raise ImageError(f"not a RouterOS version: {text!r}")
    return match.group(0)


def ensure_image(version: str, *, client: httpx.Client | None = None) -> Path:
    """The blank disk of a virtual router."""

    version = clean_version(version)
    name = f"chr-{version}.img"
    target = cache_dir() / name
    if not target.exists():
        archive = _download(version, f"{name}.zip", client)
        with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
            _keep(target, bundle.read(name))
    return target


def ensure_package(version: str, *, client: httpx.Client | None = None) -> Path:
    """The package that upgrades a virtual router to ``version``."""

    version = clean_version(version)
    target = cache_dir() / f"routeros-{version}.npk"
    if not target.exists():
        _keep(target, _download(version, target.name, client))
    return target


def _keep(target: Path, body: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_suffix(".part")
    partial.write_bytes(body)
    partial.replace(target)


def _download(version: str, name: str, client: httpx.Client | None) -> bytes:
    own = client or httpx.Client(timeout=60, follow_redirects=True)
    url = f"{_BASE}/{version}/{name}"
    try:
        checksum = own.get(f"{url}.sha256")
        answer = own.get(url)
    except httpx.HTTPError as exc:
        raise ImageError(f"cannot download RouterOS {version}: {exc}") from exc
    finally:
        if client is None:
            own.close()
    if answer.status_code != 200:
        raise ImageError(f"MikroTik has no virtual router for RouterOS {version}")
    expected = checksum.text.split()[0].lower() if checksum.status_code == 200 else ""
    if hashlib.sha256(answer.content).hexdigest() != expected:
        raise ImageError(f"RouterOS {version} does not match its published checksum")
    return answer.content
