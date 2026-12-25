"""The isolation contract, faults and safety of the lab runner, without starting QEMU."""

from __future__ import annotations

import hashlib
import io
import os
import zipfile
from pathlib import Path

import httpx
import pytest

from obi.core.lab import images, runner
from obi.core.lab.convert import Conversion


def _lab(tmp_path: Path) -> runner.Lab:
    def end(router: str, port: str, vlan: int | None) -> dict[str, object]:
        return {
            "router": router, "interface": port, "address": "x", "ports": [port], "vlan": vlan,
        }  # fmt: skip

    return runner.Lab(
        tmp_path,
        tmp_path,
        "secret",
        {
            name: runner.Node(name, "7.1", ["ether1", "ether2"], 40000, 40001, 0, 384)
            for name in ("hub", "far")
        },
        [
            {"name": "direct", "ends": [end("hub", "ether1", None), end("far", "ether1", None)]},
            {"name": "tagged", "ends": [end("hub", "ether2", 5), end("far", "ether2", None)]},
        ],
    )


def test_a_router_has_no_way_out(tmp_path: Path) -> None:
    lab = _lab(tmp_path)
    args = runner.qemu_args(lab, lab.nodes["hub"], accel="tcg")
    cards = [args[i + 1] for i, arg in enumerate(args) if arg == "-netdev"]
    assert args[1] == "-nodefaults"
    assert not {"-nic", "-net"} & set(args)
    management, *data = cards
    assert management.startswith("user,") and "restrict=on" in management
    assert management.count("hostfwd=") == management.count("hostfwd=tcp:127.0.0.1:") == 2
    assert len(data) == 2
    assert all(c.startswith("dgram,") and c.count("type=unix") == 2 for c in data)


def test_cut_drops_carrier_only_where_the_field_would(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, str, bool]] = []
    monkeypatch.setattr(runner, "alive", lambda lab, node: True)
    monkeypatch.setattr(
        runner, "_qmp", lambda lab, node, cmd, a: calls.append((node.name, a["name"], a["up"]))
    )
    lab = _lab(tmp_path)
    assert runner.cut(lab, "1", end="hub") == ["hub"]
    assert calls == [("hub", "nic0", False), ("far", "nic0", True)]
    assert runner.cut(lab, "tagged") == ["far"]
    assert runner.cut(lab, "direct", silent=True) == []
    assert runner.faults(lab)["direct"] == {"cut": [], "mute": ["hub", "far"]}
    runner.slow(lab, "direct", {"loss": 5})
    assert runner.faults(lab)["direct"]["loss"] == 5
    runner.heal(lab, "direct")
    assert "direct" not in runner.faults(lab)
    with pytest.raises(runner.LabError):
        runner.cut(lab, "1", end="nobody")


def test_a_reused_pid_is_not_killed() -> None:
    runner._kill(os.getpid(), "a marker this process does not carry")


def test_too_large_a_lab_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runner.shutil, "which", lambda name: name)
    monkeypatch.setattr(runner, "host_memory_mb", lambda: 1000)
    monkeypatch.setattr(runner, "ensure_image", lambda *a: pytest.fail("downloaded"))
    with pytest.raises(runner.LabError, match="too much"):
        runner.up({"hub": Conversion(["ether1"])}, {"hub": "7.1"}, [])
    assert not runner.lab_dir().exists()


def _client(archive: bytes, checksum: str) -> httpx.Client:
    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(".sha256"):
            return httpx.Response(200, text=f"{checksum}  file")
        return httpx.Response(200, content=archive)

    return httpx.Client(transport=httpx.MockTransport(answer))


def test_image_is_verified_then_kept(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as bundle:
        bundle.writestr("chr-7.21.4.img", b"disk")
    good = hashlib.sha256(buffer.getvalue()).hexdigest()
    with pytest.raises(images.ImageError, match="checksum"):
        images.ensure_image("7.21.4", client=_client(buffer.getvalue(), "0" * 64))
    assert not images.cache_dir().exists()
    path = images.ensure_image("7.21.4 (long-term)", client=_client(buffer.getvalue(), good))
    assert path.read_bytes() == b"disk"
    assert images.ensure_image("7.21.4") == path


@pytest.mark.parametrize("bad", ["", "../7.1", "latest"])
def test_version_must_be_a_version(bad: str) -> None:
    with pytest.raises(images.ImageError):
        images.clean_version(bad)


def test_upgrade_refuses_what_it_cannot_do(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runner, "ensure_package", lambda *a: pytest.fail("downloaded"))
    monkeypatch.setattr(runner, "alive", lambda lab, node: node.name == "hub")
    lab = _lab(tmp_path)
    for name, version in (("hub", "7.1"), ("far", "7.2"), ("nobody", "7.2")):
        with pytest.raises(runner.LabError):
            runner.upgrade(lab, name, version)


def test_a_package_that_did_not_install_is_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Same:
        def __init__(self, *_: object) -> None: ...
        def run(self, command: str) -> str:
            return ""

        def wait(self, lab: runner.Lab) -> None: ...
        def close(self) -> None: ...
        def get(self, path: str) -> list[dict[str, str]]:
            return [{"version": "7.1 (stable)"}]

    monkeypatch.setattr(runner, "Router", Same)
    monkeypatch.setattr(runner, "alive", lambda lab, node: True)
    monkeypatch.setattr(runner, "ensure_package", lambda version: tmp_path / "p.npk")
    monkeypatch.setattr(runner, "_settled", lambda *a: None)
    monkeypatch.setattr(runner, "_upload", lambda *a: None)
    monkeypatch.setattr(runner, "_wait_until_down", lambda *a: None)
    lab = _lab(tmp_path)
    with pytest.raises(runner.LabError, match="still runs RouterOS 7.1"):
        runner.upgrade(lab, "hub", "7.2")
    assert lab.nodes["hub"].version == "7.1"


@pytest.mark.parametrize(("refusals", "expected"), [(2, ""), (99, "not ready")])
def test_a_refused_setup_command_is_tried_again_but_not_forever(
    monkeypatch: pytest.MonkeyPatch, refusals: int, expected: str
) -> None:
    class Slow:
        calls = 0

        def run(self, command: str) -> str:
            self.calls += 1
            return "not ready" if self.calls <= refusals else ""

    monkeypatch.setattr(runner.time, "sleep", lambda _: None)
    router = Slow()
    assert runner._run_when_ready(router, "/x") == expected  # type: ignore[arg-type]
    assert router.calls == min(refusals + 1, runner._SETUP_TRIES)
