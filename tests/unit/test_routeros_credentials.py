"""Feature 160: a RouterOS login per address range."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from obi.core.audit import _all_known_secrets
from obi.core.config import Config, ConfigError, load_config
from obi.core.drivers import mikrotik, routeros_config
from obi.core.engine import _known_secrets
from obi.core.prompt import build_system_prompt

_BASE = """
[discovery]
ranges = ["172.25.0.0/16"]

[routeros]
username = "obi-main"
password = "main-password"
"""

_RANGED = (
    _BASE
    + """
[[routeros.credentials]]
ranges = ["172.25.64.0/18"]
password = "wide-password"
use_tls = false

[[routeros.credentials]]
ranges = ["172.25.70.0/24", "172.25.80.9"]
username = "obi-narrow"
password = "narrow-password"

[[routeros.credentials]]
ranges = ["172.25.64.1"]
"""
)


def _load(tmp_path: Path, text: str) -> Config:
    path = tmp_path / "config.toml"
    path.write_text(text)
    path.chmod(0o600)
    return load_config(path)


@pytest.mark.parametrize(
    ("address", "username", "password", "port"),
    [
        ("172.25.1.1", "obi-main", "main-password", 8729),  # no entry
        ("172.25.65.2", "obi-main", "wide-password", 8728),  # username inherited
        ("172.25.70.3", "obi-narrow", "narrow-password", 8729),  # the narrower range wins
        ("172.25.80.9", "obi-narrow", "narrow-password", 8729),  # a single address
        ("172.25.64.1", "obi-main", "main-password", 8729),  # an exception inside a range
        ("router.example.net", "obi-main", "main-password", 8729),  # a hostname
        ("fd00::1", "obi-main", "main-password", 8729),  # another address family
    ],
)
def test_the_api_connection_uses_the_login_for_the_address(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    address: str,
    username: str,
    password: str,
    port: int,
) -> None:
    seen: dict[str, Any] = {}
    monkeypatch.setattr(mikrotik.librouteros, "connect", lambda **kwargs: seen.update(kwargs))
    settings = _load(tmp_path, _RANGED).routeros
    assert settings is not None
    mikrotik.MikrotikDriver(settings)._default_connect(address, 4.0)
    assert (seen["host"], seen["username"], seen["password"]) == (address, username, password)
    assert seen["port"] == port
    assert ("ssl_wrapper" in seen) is (port == 8729)


def test_entry_order_does_not_matter(tmp_path: Path) -> None:
    head, *entries = _RANGED.split("[[routeros.credentials]]")
    text = "[[routeros.credentials]]".join([head, *reversed(entries)])
    settings = _load(tmp_path, text).routeros
    assert settings is not None
    assert settings.for_address("172.25.70.3").username == "obi-narrow"
    assert settings.for_address("172.25.64.1").password.reveal() == "main-password"


def test_a_custom_port_follows_only_its_own_transport(tmp_path: Path) -> None:
    text = _BASE + "api_port = 9999\n" + _RANGED.removeprefix(_BASE)
    settings = _load(tmp_path, text).routeros
    assert settings is not None
    assert settings.for_address("172.25.70.3").port == 9999
    assert settings.for_address("172.25.65.2").port == 8728


class _Connected(Exception):
    pass


def _ssh_login(config: Config, address: str, monkeypatch: pytest.MonkeyPatch) -> tuple[str, str]:
    seen: dict[str, Any] = {}

    def connect(self: object, **kwargs: Any) -> None:
        seen.update(kwargs)
        raise _Connected

    monkeypatch.setattr(routeros_config.paramiko.SSHClient, "connect", connect)
    assert config.configs is not None
    with pytest.raises(_Connected):
        routeros_config.RouterosConfigDriver(config.configs)._default_exec(address, "/export", 1.0)
    return seen["username"], seen["password"]


def test_config_backup_inherits_the_logins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = _load(tmp_path, _RANGED + "\n[configs]\n")
    assert _ssh_login(config, "172.25.1.1", monkeypatch) == ("obi-main", "main-password")
    assert _ssh_login(config, "172.25.65.2", monkeypatch) == ("obi-main", "wide-password")
    assert _ssh_login(config, "172.25.70.3", monkeypatch) == ("obi-narrow", "narrow-password")


def test_config_backup_with_its_own_login_uses_only_that(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    own = '\n[configs]\nusername = "backup"\npassword = "backup-password"\n'
    config = _load(tmp_path, _RANGED + own)
    assert _ssh_login(config, "172.25.70.3", monkeypatch) == ("backup", "backup-password")


def test_every_password_is_redacted_everywhere(tmp_path: Path) -> None:
    config = _load(tmp_path, _RANGED)
    expected = {"main-password", "wide-password", "narrow-password"}
    assert expected <= set(_all_known_secrets(config))
    assert expected <= set(_known_secrets(config))
    assert not any(password in repr(config) for password in expected)


def test_the_prompt_names_every_account(tmp_path: Path) -> None:
    assert "as 'obi-main' or 'obi-narrow', through" in build_system_prompt(
        _load(tmp_path, _RANGED)
    )
    assert "as 'obi-main', through" in build_system_prompt(_load(tmp_path, _BASE))


@pytest.mark.parametrize(
    ("entry", "message"),
    [
        ('password = "hidden-value"', "entry 1 needs 'ranges'"),
        ('ranges = []\npassword = "hidden-value"', "entry 1 needs 'ranges'"),
        ('ranges = ["172.25.300.0/24"]\npassword = "hidden-value"', "not an address or CIDR"),
        ('ranges = ["172.25.1.0/24"]\npasword = "hidden-value"', "unknown key.*pasword"),
        ('ranges = ["172.25.1.0/24"]\npassword = ""', "'password' must be"),
        ('ranges = ["172.25.1.0/24"]\nuse_tls = "no"', "'use_tls' must be"),
        ('ranges = ["172.25.1.0/24"]\napi_port = 70000', "'api_port' must be"),
    ],
)
def test_a_bad_entry_is_refused_without_quoting_the_password(
    tmp_path: Path, entry: str, message: str
) -> None:
    with pytest.raises(ConfigError, match=message) as caught:
        _load(tmp_path, f"{_BASE}\n[[routeros.credentials]]\n{entry}\n")
    assert "hidden-value" not in str(caught.value)


def test_the_same_range_twice_is_refused(tmp_path: Path) -> None:
    entry = '\n[[routeros.credentials]]\nranges = ["172.25.1.0/24"]\n'
    with pytest.raises(ConfigError, match="already in entry 1"):
        _load(tmp_path, _BASE + entry + entry)


def test_single_brackets_are_refused(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="double brackets"):
        _load(tmp_path, _BASE + '\n[routeros.credentials]\nranges = ["172.25.1.0/24"]\n')
