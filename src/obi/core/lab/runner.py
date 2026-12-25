"""Starts, breaks and stops the lab (feature 157). The only module here that runs programs.

Isolation is fixed in :func:`qemu_args` (contracts/isolation.md): a router's cards are one
``restrict=on`` user card, reachable from 127.0.0.1 only, and unix sockets to the relay.
"""

from __future__ import annotations

import contextlib
import json
import os
import platform
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import httpx

from obi.core.lab import wire
from obi.core.lab.compare import Snapshot
from obi.core.lab.convert import Conversion, prepare_commands
from obi.core.lab.images import clean_version, ensure_image, ensure_package
from obi.core.lab.topology import Link

_QEMU = "qemu-system-x86_64"
_MGMT_NET = "192.0.2.0/24"
_MGMT_ADDRESS = "192.0.2.15"
_BOOT_TIMEOUT_S = 420.0
#: QEMU's own overhead beyond the router's memory, measured under software emulation.
_OVERHEAD_MB = 150
_SETUP_TRIES = 6
_MEMORY_SHARE = 0.4

Say = Callable[[str], None]


class LabError(Exception):
    """The lab cannot do this; the message is for the operator."""


@dataclass
class Node:
    name: str
    version: str
    ports: list[str]
    http_port: int = 0
    ssh_port: int = 0
    pid: int = 0
    memory_mb: int = 0
    image: str = ""
    loaded: int = 0
    left_out: int = 0
    failed: list[list[str]] = field(default_factory=list)  # [line, router's answer]


@dataclass
class Lab:
    directory: Path
    sockets: Path
    password: str
    nodes: dict[str, Node]
    links: list[dict[str, Any]]
    wire_pid: int = 0

    def save(self) -> None:
        data = asdict(self) | {"directory": str(self.directory), "sockets": str(self.sockets)}
        _write_private(self.directory / "lab.json", json.dumps(data, indent=1))

    def link(self, ref: str) -> dict[str, Any]:
        for number, link in enumerate(self.links, start=1):
            if ref in (str(number), link["name"]):
                return link
        raise LabError(f"no link {ref!r}; `obi lab status` lists them")

    def node(self, name: str) -> Node:
        if name not in self.nodes:
            raise LabError(f"{name} is not in the lab ({', '.join(self.nodes)})")
        return self.nodes[name]


def lab_dir() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or os.path.join(Path.home(), ".local", "state")
    return Path(base) / "obi" / "lab"


def _write_private(path: Path, text: str) -> None:
    partial = path.with_suffix(".part")
    with os.fdopen(os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as handle:
        handle.write(text)
    partial.replace(path)


def load(directory: Path | None = None) -> Lab:
    directory = directory or lab_dir()
    try:
        data = json.loads((directory / "lab.json").read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise LabError("no lab is running; start one with `obi lab up`") from exc
    nodes = {name: Node(**row) for name, row in data["nodes"].items()}
    return Lab(
        directory, Path(data["sockets"]), data["password"], nodes, data["links"], data["wire_pid"]
    )


# --- the virtual machine --------------------------------------------------------------------------


def acceleration() -> str:
    """KVM on an x86 Linux host, otherwise emulation."""

    x86 = platform.machine().lower() in ("x86_64", "amd64")
    return "kvm" if x86 and os.access("/dev/kvm", os.R_OK | os.W_OK) else "tcg"


def router_memory_mb(ports: int) -> int:
    return max(384, 256 + 8 * ports)  # MikroTik's formula for one CPU


def total_cost_mb(port_counts: list[int]) -> int:
    return sum(router_memory_mb(count) + _OVERHEAD_MB for count in port_counts)


def host_memory_mb() -> int:
    return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") // (1024 * 1024)


def _socket(lab: Lab, node: Node, index: int, side: str) -> str:
    return str(lab.sockets / f"{list(lab.nodes).index(node.name)}-{index}.{side}")


def qemu_args(lab: Lab, node: Node, *, accel: str) -> list[str]:
    number = list(lab.nodes).index(node.name)
    args = [
        _QEMU, "-nodefaults", "-M", "q35", "-cpu", "host" if accel == "kvm" else "max",
        "-accel", accel, "-smp", "1", "-m", str(node.memory_mb), "-display", "none",
        "-serial", f"file:{lab.directory / (node.name + '.console')}",
        "-qmp", f"unix:{lab.sockets / f'{number}.qmp'},server=on,wait=off",
        "-drive", f"file={lab.directory / (node.name + '.qcow2')},if=virtio,format=qcow2",
        "-netdev",
        f"user,id=mgmt,restrict=on,ipv6=off,net={_MGMT_NET},"
        f"hostfwd=tcp:127.0.0.1:{node.http_port}-{_MGMT_ADDRESS}:80,"
        f"hostfwd=tcp:127.0.0.1:{node.ssh_port}-{_MGMT_ADDRESS}:22",
        "-device", f"virtio-net-pci,netdev=mgmt,mac=52:54:00:{number:02x}:00:01",
    ]  # fmt: skip
    for index in range(len(node.ports)):
        args += [
            "-netdev",
            f"dgram,id=n{index},local.type=unix,local.path={_socket(lab, node, index, 'r')},"
            f"remote.type=unix,remote.path={_socket(lab, node, index, 'w')}",
            "-device",
            f"virtio-net-pci,netdev=n{index},id=nic{index},mac=52:54:00:{number:02x}:01:{index:02x}",
        ]
    return args


def _is_ours(pid: int, marker: str) -> bool:
    """A recorded pid may have been reused; only a command line naming this lab is ours."""

    if pid <= 0:
        return False
    result = subprocess.run(
        ["ps", "-ww", "-o", "command=", "-p", str(pid)], capture_output=True, text=True, check=False
    )
    return marker in result.stdout


def _kill(pid: int, marker: str, sig: signal.Signals = signal.SIGTERM) -> None:
    if not _is_ours(pid, marker):
        return
    os.kill(pid, sig)
    for _ in range(50):
        with contextlib.suppress(ChildProcessError):
            os.waitpid(pid, os.WNOHANG)
        if not _is_ours(pid, marker):
            return
        time.sleep(0.1)
    if _is_ours(pid, marker):
        os.kill(pid, signal.SIGKILL)


def alive(lab: Lab, node: Node) -> bool:
    return _is_ours(node.pid, str(lab.directory / f"{node.name}.qcow2"))


def _start_node(lab: Lab, node: Node) -> None:
    for index in range(len(node.ports)):
        Path(_socket(lab, node, index, "r")).unlink(missing_ok=True)
    with (lab.directory / f"{node.name}.qemu").open("w") as output:
        process = subprocess.Popen(
            qemu_args(lab, node, accel=acceleration()),
            stdin=subprocess.DEVNULL, stdout=output, stderr=output, start_new_session=True,
        )  # fmt: skip
    node.pid = process.pid


# --- talking to a lab router ----------------------------------------------------------------------


class Router:
    """The management connection of one lab router: always 127.0.0.1."""

    def __init__(self, node: Node, password: str) -> None:
        self._node = node
        self._http = httpx.Client(
            base_url=f"http://127.0.0.1:{node.http_port}/rest",
            auth=("admin", password),
            timeout=60,
            trust_env=False,
        )

    def close(self) -> None:
        self._http.close()

    def get(self, path: str) -> list[dict[str, Any]]:
        try:
            response = self._http.get(path)
            response.raise_for_status()
            body = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise LabError(f"{self._node.name} did not answer: {exc}") from exc
        return body if isinstance(body, list) else [body]

    def run(self, command: str) -> str:
        """The router's output; RouterOS reports a failed command here too, as text."""

        try:
            response = self._http.post("/execute", json={"script": command, "as-string": True})
            body = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise LabError(f"{self._node.name} did not answer: {exc}") from exc
        if response.status_code >= 400:
            return str(body.get("detail") or body.get("message") or response.status_code)
        return str(body.get("ret", "")).strip()

    def wait(self, lab: Lab) -> None:
        deadline = time.monotonic() + _BOOT_TIMEOUT_S
        while time.monotonic() < deadline:
            if not alive(lab, self._node):
                said = (lab.directory / f"{self._node.name}.qemu").read_text(errors="replace")
                raise LabError(f"{self._node.name} stopped while booting: {said.strip()[-300:]}")
            try:
                if self._http.get("/system/resource", timeout=5).status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            time.sleep(2)
        raise LabError(f"{self._node.name} did not boot in {_BOOT_TIMEOUT_S / 60:.0f} minutes")


def _run_when_ready(router: Router, command: str) -> str:
    """Run a setup command, again if refused: a router that just booted refuses some at first."""

    for _ in range(_SETUP_TRIES - 1):
        if not (answer := router.run(command)):
            return answer
        time.sleep(2)
    return router.run(command)


def _prepare_and_load(lab: Lab, node: Node, conversion: Conversion, say: Say) -> None:
    blank = Router(node, "")
    try:
        blank.wait(lab)
        for command in prepare_commands(node.ports, lab.password, conversion.bonded):
            answer = _run_when_ready(blank, command)
            if answer:
                shown = command.split("password")[0]
                raise LabError(f"{node.name} refused its setup: {shown}: {answer}")
    finally:
        blank.close()
    say(f"{node.name}: booted, loading {len(conversion.commands)} lines")
    router = Router(node, lab.password)
    try:
        for command in conversion.commands:
            answer = router.run(command)
            if answer:
                node.failed.append([command, " ".join(answer.split())[:300]])
            else:
                node.loaded += 1
    finally:
        router.close()
    node.left_out = len(conversion.left_out)


# --- lab lifecycle --------------------------------------------------------------------------------


def _link_row(link: Link) -> dict[str, Any]:
    return {
        "name": link.name,
        "ends": [
            {
                "router": end.router,
                "interface": end.interface,
                "address": end.address,
                "ports": list(end.attachment.ports),
                "vlan": end.attachment.vlan,
            }
            for end in link.ends
        ],
    }


def up(
    conversions: dict[str, Conversion],
    versions: dict[str, str],
    links: list[Link],
    *,
    say: Say = lambda _: None,
    force: bool = False,
) -> Lab:
    directory = lab_dir()
    if (directory / "lab.json").exists():
        raise LabError("a lab already exists; stop it with `obi lab down`")
    for program in (_QEMU, "qemu-img"):
        if shutil.which(program) is None:
            raise LabError(f"{program} is not installed (`brew install qemu`)")
    cost = total_cost_mb([len(c.ports) for c in conversions.values()])
    if cost > host_memory_mb() * _MEMORY_SHARE and not force:
        raise LabError(
            f"{len(conversions)} routers need about {cost / 1024:.1f} GB, too much of this "
            f"machine's {host_memory_mb() / 1024:.0f} GB; choose fewer, or use --force"
        )
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    directory.chmod(0o700)
    images = {version: ensure_image(version) for version in dict.fromkeys(versions.values())}
    lab = Lab(
        directory,
        # Unix socket paths are limited to about 100 characters, so not under the state directory.
        Path(tempfile.mkdtemp(prefix="obilab-", dir="/tmp")),
        secrets.token_urlsafe(18),
        {
            name: Node(
                name,
                versions[name],
                conversion.ports,
                memory_mb=router_memory_mb(len(conversion.ports)),
                image=str(images[versions[name]]),
            )
            for name, conversion in conversions.items()
        },
        [_link_row(link) for link in links],
    )
    try:
        _start(lab, conversions, say)
    except BaseException:
        down(lab)
        raise
    return lab


def _free_ports(count: int) -> list[int]:
    holders = [socket.socket() for _ in range(count)]
    try:
        for holder in holders:
            holder.bind(("127.0.0.1", 0))
        return [holder.getsockname()[1] for holder in holders]
    finally:
        for holder in holders:
            holder.close()


def _start(lab: Lab, conversions: dict[str, Conversion], say: Say) -> None:
    free = _free_ports(2 * len(lab.nodes))
    for node in lab.nodes.values():
        node.http_port, node.ssh_port = free.pop(), free.pop()
    ports = [
        {
            "router": node.name,
            "port": port,
            "wire": _socket(lab, node, index, "w"),
            "router_socket": _socket(lab, node, index, "r"),
        }
        for node in lab.nodes.values()
        for index, port in enumerate(node.ports)
    ]
    _write_private(lab.directory / "wire.json", json.dumps({"ports": ports, "links": lab.links}))
    (lab.directory / wire.FAULTS).unlink(missing_ok=True)
    lab.save()
    _start_wire(lab)
    lab.save()
    for node in lab.nodes.values():
        disk = lab.directory / f"{node.name}.qcow2"
        disk.unlink(missing_ok=True)
        subprocess.run(
            ["qemu-img", "create", "-q", "-f", "qcow2", "-F", "raw", "-b", node.image, str(disk)],
            check=True, capture_output=True,
        )  # fmt: skip
        _start_node(lab, node)
        lab.save()
        say(f"{node.name}: starting RouterOS {node.version}")
    with ThreadPoolExecutor(max_workers=max(1, len(lab.nodes))) as pool:
        jobs = [
            pool.submit(_prepare_and_load, lab, node, conversions[node.name], say)
            for node in lab.nodes.values()
        ]
        for job in jobs:
            job.result()
    lab.save()


def _start_wire(lab: Lab) -> None:
    with (lab.directory / "wire.log").open("w") as output:
        lab.wire_pid = subprocess.Popen(
            [sys.executable, "-m", "obi.core.lab.wire", str(lab.directory)],
            stdin=subprocess.DEVNULL, stdout=output, stderr=output, start_new_session=True,
        ).pid  # fmt: skip


def wire_alive(lab: Lab) -> bool:
    return _is_ours(lab.wire_pid, "obi.core.lab.wire")


def down(lab: Lab) -> None:
    for node in lab.nodes.values():
        _kill(node.pid, str(lab.directory / f"{node.name}.qcow2"))
    _kill(lab.wire_pid, "obi.core.lab.wire")
    shutil.rmtree(lab.sockets, ignore_errors=True)
    for node in lab.nodes.values():
        (lab.directory / f"{node.name}.qcow2").unlink(missing_ok=True)
    for name in ("lab.json", "wire.json", wire.FAULTS):
        (lab.directory / name).unlink(missing_ok=True)


def power(lab: Lab, name: str, on: bool) -> None:
    node = lab.node(name)
    if alive(lab, node) == on:
        raise LabError(f"{name} is already {'on' if on else 'off'}")
    if on:
        _start_node(lab, node)
        lab.save()
        router = Router(node, lab.password)
        try:
            router.wait(lab)
        finally:
            router.close()
        for link in lab.links:
            _apply_carrier(lab, link)
    else:
        _kill(node.pid, str(lab.directory / f"{name}.qcow2"), signal.SIGKILL)


# --- upgrade --------------------------------------------------------------------------------------


def snapshot(lab: Lab, name: str) -> Snapshot:
    """What an upgrade of ``name`` could change, on it and on the routers around it."""

    router = Router(lab.node(name), lab.password)
    try:
        version = str(router.get("/system/resource")[0].get("version", "")).split(" ")[0]
        export = router.run("/export terse")
        crashes = sum("malfunction" in str(row.get("message")) for row in router.get("/log"))
    finally:
        router.close()
    return Snapshot(version, export, crashes, link_states(lab), _active_routes(lab))


def _active_routes(lab: Lab) -> dict[str, set[tuple[str, str]]]:
    found: dict[str, set[tuple[str, str]]] = {}
    for node in lab.nodes.values():
        if not alive(lab, node):
            continue
        router = Router(node, lab.password)
        try:
            found[node.name] = {
                (str(row.get("dst-address")), str(row.get("gateway", "")))
                for row in router.get("/ip/route")
                if row.get("active") == "true"
            }
        finally:
            router.close()
    return found


def _settled(lab: Lab, name: str, goal: Snapshot | None, limit: float) -> Snapshot:
    """Snapshot once the lab matches ``goal``'s links and routes, or has stopped changing."""

    deadline = time.monotonic() + limit
    last: Snapshot | None = None
    still = 0
    while True:
        now = snapshot(lab, name)
        same = last is not None and (now.links, now.routes) == (last.links, last.routes)
        still = still + 1 if same else 0
        if goal is not None and (now.links, now.routes) == (goal.links, goal.routes):
            return now
        # OSPF can sit in one state for a dead interval (40 s) before it moves on.
        if (goal is None and still >= 5) or time.monotonic() > deadline:
            return now
        last = now
        time.sleep(4)


def upgrade(
    lab: Lab, name: str, version: str, *, say: Say = lambda _: None
) -> tuple[Snapshot, Snapshot, float]:
    """Install ``version`` the way it is done on a real router: package, then reboot.

    Returns the lab before, the lab after, and how many seconds the router was away.
    """

    node = lab.node(name)
    version = clean_version(version)
    if not alive(lab, node):
        raise LabError(f"{name} is off")
    if node.version == version:
        raise LabError(f"{name} already runs RouterOS {version}")
    package = ensure_package(version)
    say("waiting for the lab to settle")
    before = _settled(lab, name, None, 90)
    say(f"{name}: installing RouterOS {version}")
    _upload(node, lab.password, package)
    started = time.monotonic()
    router = Router(node, lab.password)
    try:
        with contextlib.suppress(LabError):  # the connection dies with the reboot
            router.run("/system/reboot")
        _wait_until_down(node, lab.password)
        router.wait(lab)
        away = time.monotonic() - started
        running = str(router.get("/system/resource")[0].get("version", "")).split(" ")[0]
    finally:
        router.close()
    if running != version:
        raise LabError(f"{name} did not take the package: it still runs RouterOS {running}")
    node.version = version
    lab.save()
    say(f"{name}: back on {version}, waiting for its links")
    return before, _settled(lab, name, before, 90), away


def _wait_until_down(node: Node, password: str) -> None:
    probe = httpx.Client(auth=("admin", password), timeout=2, trust_env=False)
    try:
        for _ in range(60):
            try:
                probe.get(f"http://127.0.0.1:{node.http_port}/rest/system/identity")
            except httpx.HTTPError:
                return
            time.sleep(0.5)
    finally:
        probe.close()
    raise LabError(f"{node.name} did not reboot")


def _upload(node: Node, password: str, package: Path) -> None:
    import paramiko  # local: only an upgrade needs it

    client = paramiko.SSHClient()
    # A throwaway router on 127.0.0.1 that made its key a minute ago: there is nothing to check.
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    try:
        client.connect(
            "127.0.0.1", node.ssh_port, "admin", password,
            timeout=30, banner_timeout=30, look_for_keys=False, allow_agent=False,
        )  # fmt: skip
        with client.open_sftp() as files:
            files.put(str(package), package.name)
    except (OSError, EOFError, paramiko.SSHException) as exc:
        raise LabError(f"{node.name}: cannot copy the package to it: {exc}") from exc
    finally:
        client.close()


# --- faults ---------------------------------------------------------------------------------------


def faults(lab: Lab) -> dict[str, dict[str, Any]]:
    try:
        data = json.loads((lab.directory / wire.FAULTS).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _set_fault(lab: Lab, link: dict[str, Any], change: dict[str, Any] | None) -> None:
    current = faults(lab)
    if change is None:
        current.pop(link["name"], None)
    else:
        current[link["name"]] = current.get(link["name"], {}) | change
    _write_private(lab.directory / wire.FAULTS, json.dumps(current))
    _apply_carrier(lab, link)


def loses_carrier(lab: Lab, link: dict[str, Any], router: str) -> bool:
    """Whether a cut is visible on the router's port. Behind a switch, or on a port that carries
    other links, the port stays up, as it would in the field."""

    end = next(e for e in link["ends"] if e["router"] == router)
    if end["vlan"] is not None:
        return False
    shared = [
        other
        for other in lab.links
        if other is not link
        for e in other["ends"]
        if e["router"] == router and set(e["ports"]) & set(end["ports"])
    ]
    return not shared


def cut(lab: Lab, ref: str, *, end: str | None = None, silent: bool = False) -> list[str]:
    """Break a link; returns the routers whose port goes down."""

    link = lab.link(ref)
    routers = [e["router"] for e in link["ends"]]
    if end is not None and end not in routers:
        raise LabError(f"{end} is not an end of {link['name']}")
    chosen = [end] if end else routers
    if silent:
        _set_fault(lab, link, {"cut": [], "mute": chosen})
        return []
    _set_fault(lab, link, {"cut": chosen, "mute": []})
    return [router for router in chosen if loses_carrier(lab, link, router)]


def slow(lab: Lab, ref: str, values: dict[str, float]) -> None:
    _set_fault(lab, lab.link(ref), dict(values))


def heal(lab: Lab, ref: str) -> None:
    _set_fault(lab, lab.link(ref), None)


def _apply_carrier(lab: Lab, link: dict[str, Any]) -> None:
    down_at = faults(lab).get(link["name"], {}).get("cut", [])
    for end in link["ends"]:
        router = end["router"]
        node = lab.nodes[router]
        if not loses_carrier(lab, link, router) or not alive(lab, node):
            continue
        for port in end["ports"]:
            _qmp(
                lab,
                node,
                "set_link",
                {"name": f"nic{node.ports.index(port)}", "up": router not in down_at},
            )


def _qmp(lab: Lab, node: Node, command: str, arguments: dict[str, Any]) -> None:
    path = lab.sockets / f"{list(lab.nodes).index(node.name)}.qmp"
    try:
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(10)
            sock.connect(str(path))
            stream = sock.makefile("rw", encoding="utf-8")
            stream.readline()  # greeting
            for request in (
                {"execute": "qmp_capabilities"},
                {"execute": command, "arguments": arguments},
            ):
                stream.write(json.dumps(request) + "\n")
                stream.flush()
                while True:
                    reply = json.loads(stream.readline() or '{"error": {"desc": "closed"}}')
                    if "error" in reply:
                        raise LabError(f"{node.name}: {reply['error'].get('desc')}")
                    if "return" in reply:
                        break
    except (OSError, ValueError) as exc:
        raise LabError(f"{node.name}: cannot reach its virtual machine: {exc}") from exc


# --- status ---------------------------------------------------------------------------------------


def link_states(lab: Lab) -> dict[str, dict[str, dict[str, str]]]:
    """link -> router -> {"ospf": state, "bfd": state}; "off" for a router without power."""

    seen: dict[str, dict[str, dict[str, str]]] = {}
    for node in lab.nodes.values():
        if not alive(lab, node):
            seen[node.name] = {}
            continue
        router = Router(node, lab.password)
        try:
            seen[node.name] = {
                "ospf": {
                    row.get("address", "").split("%")[0]: row.get("state", "?")
                    for row in router.get("/routing/ospf/neighbor")
                },
                "bfd": {
                    row.get("remote-address", "").split("%")[0]: row.get("state", "?")
                    for row in router.get("/routing/bfd/session")
                },
            }
        finally:
            router.close()
    result: dict[str, dict[str, dict[str, str]]] = {}
    for link in lab.links:
        a, b = link["ends"]
        result[link["name"]] = {
            here["router"]: {
                kind: seen[here["router"]].get(kind, {}).get(there["address"], "none")
                if seen[here["router"]]
                else "off"
                for kind in ("ospf", "bfd")
            }
            for here, there in ((a, b), (b, a))
        }
    return result
