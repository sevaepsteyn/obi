"""launchd-backed supervision of obi's always-on daemons (feature 081).

obi has two always-on processes — the Slack listener (``obi slack run``) and the web server
(``obi web serve``). This module is the supervision engine behind the per-daemon lifecycle verbs
(``start`` / ``stop`` / ``restart`` / ``status`` / ``logs``): it renders a per-user launchd
LaunchAgent plist, drives ``launchctl`` in the ``gui/<uid>`` domain, parses ``launchctl print`` for
status, probes real liveness (a ``/healthz`` GET for the web server, a heartbeat file for the
listener), and reads the cron collectors' freshness. All logic lives here; the CLI verbs are thin
adapters (Constitution Principle III).

Feature 159 adds the headless form (``[service] headless``): the same job as a *system* LaunchDaemon
that runs as this account from boot, with nobody logged in. Only an administrator can install or
remove one, and obi never runs as root: it writes the plist into its own state folder and returns
the ``sudo`` commands that put it in place. Status needs no rights, and restart ends the account's
own process, which launchd starts again.

macOS-only at the ``launchctl`` boundary; the pure helpers (plist render, status parse, heartbeat
interpretation, collector freshness, the worktree guard) are platform-independent and unit-tested
without a Mac.
"""

from __future__ import annotations

import contextlib
import json
import os
import plistlib
import pwd
import re
import shlex
import signal
import socket
import ssl
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, replace
from enum import Enum
from http.client import HTTPSConnection
from pathlib import Path

from obi.core.config import ServiceSettings, default_service_dir, valid_instance_name

LAUNCH_AGENTS_DIR = Path.home() / "Library" / "LaunchAgents"
LAUNCH_DAEMONS_DIR = Path("/Library/LaunchDaemons")

THROTTLE_INTERVAL = 10  # seconds; bounds launchd restart frequency so a bad config can't crash-loop
HEARTBEAT_INTERVAL = 15.0  # seconds between listener heartbeats while connected
HEARTBEAT_STALE_AFTER = HEARTBEAT_INTERVAL * 3  # 45 s: alive-but-no-beat ⇒ "possibly wedged"

# The launchd PATH for supervised daemons: the venv bin (so `obi` resolves its own siblings) plus
# the system dirs `obi web serve` needs to shell out to `openssl` for first-run cert generation.
# Homebrew comes last: the radio's loudness stage needs its ffmpeg, and launchd's own PATH never has
# it, but a Homebrew `openssl` must not replace the system one.
_SYSTEM_PATH = "/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin:/usr/local/bin"

# The project develops features in worktrees under ~/src/obi-worktrees (docs/development/worktrees).
# A supervised daemon must never point at one (deleted after the feature merges) — see FR-007.
WORKTREE_MARKER = "/obi-worktrees/"


class ServiceError(Exception):
    """A daemon-management operation failed (wrong platform, launchctl error, guard tripped)."""


class ServiceKind(Enum):
    SLACK = "slack"
    WEB = "web"
    RADIO = "radio"
    INCIDENTS = "incidents"


def _state_dir() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or os.path.join(Path.home(), ".local", "state")
    return Path(base) / "obi"


@dataclass(frozen=True)
class ServiceSpec:
    """The static description of one supervised daemon (see specs/081 data-model)."""

    name: str  # "slack" / "web" — the CLI namespace
    label: str  # "com.obi.web", or "com.obi.<instance>.web" — launchd label + plist basename
    verb: tuple[str, ...]  # foreground args appended to the obi exec, e.g. ("slack", "run")
    log_path: Path  # StandardOut/ErrPath — the existing daemon log
    kind: ServiceKind
    headless: bool = False  # 159: a system LaunchDaemon instead of a LaunchAgent

    @property
    def plist_path(self) -> Path:
        folder = LAUNCH_DAEMONS_DIR if self.headless else LAUNCH_AGENTS_DIR
        return folder / f"{self.label}.plist"

    @property
    def draft_path(self) -> Path:
        """Where the headless plist waits for an administrator to install it."""

        return default_service_dir() / f"{self.label}.plist"

    @property
    def heartbeat_path(self) -> Path:
        return default_service_dir() / f"{self.name}.heartbeat.json"


def account_name() -> str:
    return pwd.getpwuid(os.getuid()).pw_name


def _label(name: str, service: ServiceSettings | None) -> str:
    if service is None or (service.instance is None and not service.headless):
        return f"com.obi.{name}"
    instance = service.instance or account_name()
    if not valid_instance_name(instance):
        raise ServiceError(
            f"the account name {instance!r} cannot be part of a service name — "
            "set [service] instance (letters, digits, '-', '_')."
        )
    return f"com.obi.{instance}.{name}"


def _spec(
    kind: ServiceKind, verb: str, log_name: str, service: ServiceSettings | None
) -> ServiceSpec:
    return ServiceSpec(
        name=kind.value,
        label=_label(kind.value, service),
        verb=(kind.value, verb),
        log_path=_state_dir() / log_name,
        kind=kind,
        headless=service is not None and service.headless,
    )


# Without settings a spec has the first instance's names; its log and heartbeat paths are the same
# either way, so callers that only read those need not pass any.


def slack_spec(service: ServiceSettings | None = None) -> ServiceSpec:
    return _spec(ServiceKind.SLACK, "run", "slack.log", service)


def web_spec(service: ServiceSettings | None = None) -> ServiceSpec:
    return _spec(ServiceKind.WEB, "serve", "web-serve.log", service)


def radio_spec(service: ServiceSettings | None = None) -> ServiceSpec:
    # feature 088: the walkie-talkie station daemon. Continuous audio capture + on-device
    # transcription — the ProcessType Standard rule below is load-bearing for it (darwin-bg
    # would starve the capture pipeline exactly like the 13s-vs-1.4s git reads).
    return _spec(ServiceKind.RADIO, "run", "radio.log", service)


def incidents_spec(service: ServiceSettings | None = None) -> ServiceSpec:
    # feature 145: groups failures into incidents; stage "silent" records and sends nothing.
    return _spec(ServiceKind.INCIDENTS, "run", "incidents.log", service)


def spec_for(name: str, service: ServiceSettings | None = None) -> ServiceSpec:
    for spec in all_specs(service):
        if spec.name == name:
            return spec
    raise ServiceError(f"unknown service {name!r}")  # pragma: no cover — CLI passes a known name


def all_specs(service: ServiceSettings | None = None) -> list[ServiceSpec]:
    return [slack_spec(service), web_spec(service), radio_spec(service), incidents_spec(service)]


# --------------------------------------------------------------------------------------------------
# Platform + primary-checkout guard
# --------------------------------------------------------------------------------------------------


def is_macos() -> bool:
    return sys.platform == "darwin"


def require_macos() -> None:
    if not is_macos():
        raise ServiceError(
            "daemon supervision uses macOS launchd and is only available on macOS "
            "(`run` and the collector panel still work here)."
        )


def resolve_obi_exec() -> Path:
    """The obi executable to supervise — the sibling ``obi`` of the running interpreter.

    launchd needs an absolute program path; ``sys.executable`` is ``…/.venv/bin/python3``, whose
    sibling ``obi`` is the console-script shim installed by the same venv. We deliberately do NOT
    ``.resolve()`` it: the venv's ``python3`` is a symlink to the real (uv-managed) interpreter,
    and resolving would point at ``…/uv/python/.../bin`` — which has no ``obi`` shim, so launchd
    would fail to exec it (``EX_CONFIG``). The venv ``bin`` directory is the correct, stable home.
    """

    return Path(sys.executable).parent / "obi"


def assert_primary_checkout(exec_path: Path) -> None:
    """Refuse an obi exec inside a feature worktree — daemons run from the primary checkout."""

    if WORKTREE_MARKER in str(exec_path.resolve()):
        raise ServiceError(
            f"{exec_path} is inside a feature worktree — a supervised daemon must run from the "
            "primary checkout (~/src/obi). Run this from the primary checkout, or pass "
            "--exec <path-to-primary-obi> if you really mean it."
        )


def primary_workdir(exec_path: Path) -> Path:
    """A stable ``WorkingDirectory`` for the plist: the repo root above the venv (else parent)."""

    resolved = exec_path.resolve()
    for parent in resolved.parents:
        if (parent / "pyproject.toml").exists():
            return parent
    return resolved.parent


# --------------------------------------------------------------------------------------------------
# Plist rendering
# --------------------------------------------------------------------------------------------------


def render_plist(
    spec: ServiceSpec,
    *,
    obi_exec: Path,
    run_at_login: bool,
    environment: dict[str, str],
    workdir: Path,
) -> bytes:
    """The LaunchAgent plist for one daemon. Returns XML bytes.

    Carries NO secret — the daemon reads ``~/.config/obi/config.toml`` at runtime. PATH includes the
    venv bin (so ``obi`` resolves its own siblings) and ``/usr/bin`` (so ``obi web serve`` can shell
    out to ``openssl``). ``KeepAlive`` + ``ThrottleInterval`` give crash-restart without a
    crash-loop; ``RunAtLoad`` is the start-at-login policy (headless: start at boot). A headless
    plist also names the account to run as, and the login variables no session provides.
    """

    env: dict[str, str] = {"PATH": f"{obi_exec.resolve().parent}:{_SYSTEM_PATH}"}
    if spec.headless:
        env.update(HOME=str(Path.home()), USER=account_name(), LOGNAME=account_name())
    env.update(environment)  # operator escape hatch wins (e.g. an env-based API key)
    plist: dict[str, object] = {
        "Label": spec.label,
        "ProgramArguments": [str(obi_exec), *spec.verb],
        "RunAtLoad": run_at_login,
        "KeepAlive": True,
        "ThrottleInterval": THROTTLE_INTERVAL,
        "StandardOutPath": str(spec.log_path),
        "StandardErrorPath": str(spec.log_path),
        "WorkingDirectory": str(workdir),
        # Standard, NOT "Background": Background is darwin-bg — E-core scheduling + throttled
        # disk I/O for the service AND every subprocess it spawns. Live 2026-08-19: the CFG
        # board's 33 config-repo git reads took 13 s under the throttle vs 1.4 s at Standard
        # (the operator felt it as "the conf widget takes many seconds"); voice/TTS and every
        # other server-side read paid the same tax. These are interactive services.
        "ProcessType": "Standard",
        "EnvironmentVariables": env,
    }
    if spec.headless:
        plist["UserName"] = account_name()
    return plistlib.dumps(plist)


# --------------------------------------------------------------------------------------------------
# launchctl wrappers (gui/<uid> domain; system for a headless service)
# --------------------------------------------------------------------------------------------------


def _domain_target() -> str:
    return f"gui/{os.getuid()}"


def _service_target(spec: ServiceSpec) -> str:
    return f"system/{spec.label}" if spec.headless else f"{_domain_target()}/{spec.label}"


def _launchctl(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(["launchctl", *args], capture_output=True, text=True)
    if check and proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise ServiceError(f"launchctl {' '.join(args)} failed ({proc.returncode}): {detail}")
    return proc


def bootstrap(spec: ServiceSpec) -> None:
    require_macos()
    _launchctl("bootstrap", _domain_target(), str(spec.plist_path))


def enable(spec: ServiceSpec) -> None:
    require_macos()
    _launchctl("enable", _service_target(spec))


def kickstart(spec: ServiceSpec, *, restart: bool = False) -> None:
    require_macos()
    args = ["kickstart"]
    if restart:
        args.append("-k")
    args.append(_service_target(spec))
    _launchctl(*args)


def bootout(spec: ServiceSpec, *, missing_ok: bool = True) -> None:
    """Unload the job (this is how `stop` defeats KeepAlive). A not-loaded job is a benign no-op."""

    require_macos()
    proc = _launchctl("bootout", _service_target(spec), check=False)
    if proc.returncode != 0 and not missing_ok:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise ServiceError(f"launchctl bootout failed ({proc.returncode}): {detail}")


def print_service(spec: ServiceSpec) -> str | None:
    """Raw ``launchctl print`` text, or ``None`` when the job is not loaded (not an error)."""

    require_macos()
    proc = _launchctl("print", _service_target(spec), check=False)
    if proc.returncode != 0:
        return None
    return proc.stdout


# --------------------------------------------------------------------------------------------------
# Status
# --------------------------------------------------------------------------------------------------


@dataclass
class LaunchdState:
    installed: bool  # the plist file exists on disk
    loaded: bool  # launchd knows the job
    pid: int | None  # running PID, if any
    last_exit: int | None  # last exit code (non-zero after a crash)

    @property
    def running(self) -> bool:
        return self.pid is not None


def _int_or_none(text: str) -> int | None:
    try:
        return int(text.strip())
    except ValueError:
        return None


def parse_launchd_state(text: str, *, installed: bool) -> LaunchdState:
    """Scrape ``launchctl print`` for pid / last-exit. Lenient: missing keys ⇒ ``None``."""

    pid: int | None = None
    last_exit: int | None = None
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("pid = "):
            pid = _int_or_none(line.split("=", 1)[1])
        elif line.startswith("last exit code = "):
            last_exit = _int_or_none(line.split("=", 1)[1])
    return LaunchdState(installed=installed, loaded=True, pid=pid, last_exit=last_exit)


def service_state(spec: ServiceSpec) -> LaunchdState:
    installed = spec.plist_path.exists()
    if not is_macos():
        return LaunchdState(installed=installed, loaded=False, pid=None, last_exit=None)
    text = print_service(spec)
    if text is None:
        return LaunchdState(installed=installed, loaded=False, pid=None, last_exit=None)
    return parse_launchd_state(text, installed=installed)


# --------------------------------------------------------------------------------------------------
# Lifecycle
# --------------------------------------------------------------------------------------------------


def install(
    spec: ServiceSpec,
    *,
    obi_exec: Path,
    run_at_login: bool,
    environment: dict[str, str],
    workdir: Path,
) -> LaunchdState:
    """Write the plist and (re)load it: bootout any stale copy, bootstrap, enable, kickstart."""

    require_macos()
    spec.plist_path.parent.mkdir(parents=True, exist_ok=True)
    spec.log_path.parent.mkdir(parents=True, exist_ok=True)
    spec.plist_path.write_bytes(
        render_plist(
            spec,
            obi_exec=obi_exec,
            run_at_login=run_at_login,
            environment=environment,
            workdir=workdir,
        )
    )
    # Idempotent (re)load: drop any prior instance so the freshly-written plist takes effect, then
    # bootstrap + enable + kickstart (kickstart starts it now even when RunAtLoad is off).
    bootout(spec, missing_ok=True)
    bootstrap(spec)
    enable(spec)
    kickstart(spec)
    return service_state(spec)


def uninstall(spec: ServiceSpec) -> None:
    """Stop the daemon and keep it stopped (bootout defeats KeepAlive). Plist left in place."""

    require_macos()
    bootout(spec, missing_ok=True)


def restart(spec: ServiceSpec) -> LaunchdState:
    require_macos()
    if spec.headless:
        return _restart_headless(spec)
    if print_service(spec) is None:
        raise ServiceError(f"{spec.label} is not loaded — run `obi {spec.name} start` first.")
    kickstart(spec, restart=True)
    return service_state(spec)


# --------------------------------------------------------------------------------------------------
# Headless form (feature 159)
# --------------------------------------------------------------------------------------------------

_SECRET_NAME = re.compile(r"key|token|secret|passw|credential", re.IGNORECASE)
KILL_AFTER = 20.0  # seconds a process may take to end before it is killed (launchd's own default)
RESTART_WAIT = 45.0  # KILL_AFTER, then launchd's ThrottleInterval, then some room


@dataclass(frozen=True)
class HeadlessPlan:
    """What stands between this service and its headless form. No commands: it is in place."""

    state: LaunchdState
    commands: list[str]  # for an administrator, in order


def _read_plist(path: Path) -> dict[str, object]:
    try:
        data = plistlib.loads(path.read_bytes())
    except (OSError, plistlib.InvalidFileException, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _screen_session_forms(spec: ServiceSpec) -> list[ServiceSpec]:
    """This account's LaunchAgent copies of a headless service that are loaded or on disk."""

    labels = dict.fromkeys((f"com.obi.{spec.name}", spec.label))
    forms = [replace(spec, label=label, headless=False) for label in labels]
    return [f for f in forms if f.plist_path.exists() or print_service(f) is not None]


def plan_headless(
    spec: ServiceSpec, *, obi_exec: Path, environment: dict[str, str], workdir: Path
) -> HeadlessPlan:
    """Write the plist draft and say which administrator commands are still needed.

    Changes nothing outside this account's own state folder.
    """

    require_macos()
    secrets = sorted(name for name in environment if _SECRET_NAME.search(name))
    if secrets:
        raise ServiceError(
            f"[service] environment has {', '.join(secrets)}: a headless service's definition is "
            "readable by every account on this Mac. Move the value to its own config section."
        )
    owner = _read_plist(spec.plist_path).get("UserName")
    if owner is not None and owner != account_name():
        raise ServiceError(
            f"{spec.label} already belongs to the account {owner!r} — "
            "choose another [service] instance."
        )

    wanted = render_plist(
        spec, obi_exec=obi_exec, run_at_login=True, environment=environment, workdir=workdir
    )
    state = service_state(spec)
    try:
        current = spec.plist_path.read_bytes() == wanted
    except OSError:
        current = False

    commands: list[str] = []
    for old in _screen_session_forms(spec):
        if print_service(old) is not None:
            commands.append(shlex.join(["sudo", "launchctl", "bootout", _service_target(old)]))
        if old.plist_path.exists():
            commands.append(shlex.join(["sudo", "rm", str(old.plist_path)]))
    if not current:
        spec.draft_path.parent.mkdir(parents=True, exist_ok=True)
        spec.draft_path.write_bytes(wanted)
        commands.append(
            shlex.join(
                ["sudo", "install", "-o", "root", "-g", "wheel", "-m", "644"]
                + [str(spec.draft_path), str(spec.plist_path)]
            )
        )
    if not (current and state.loaded):
        # launchd would create a missing log as root; this account must be able to manage it.
        spec.log_path.parent.mkdir(parents=True, exist_ok=True)
        spec.log_path.touch()
        target = _service_target(spec)
        if state.loaded:  # bootout returns before the old process has gone
            commands.append(shlex.join(["sudo", "launchctl", "bootout", target]) + "; sleep 5")
        commands.append(shlex.join(["sudo", "launchctl", "enable", target]))
        commands.append(
            shlex.join(["sudo", "launchctl", "bootstrap", "system", str(spec.plist_path)])
        )
    return HeadlessPlan(state=state, commands=commands)


def headless_removal(spec: ServiceSpec, state: LaunchdState) -> list[str]:
    """The administrator commands that stop a headless service for good."""

    commands: list[str] = []
    if state.loaded:
        commands.append(shlex.join(["sudo", "launchctl", "bootout", _service_target(spec)]))
    if state.installed:
        commands.append(shlex.join(["sudo", "rm", str(spec.plist_path)]))
    return commands


def missing_program(spec: ServiceSpec) -> str | None:
    """The installed plist's program, when that file no longer exists."""

    args = _read_plist(spec.plist_path).get("ProgramArguments")
    if not isinstance(args, list) or not args or Path(str(args[0])).exists():
        return None
    return str(args[0])


def _restart_headless(spec: ServiceSpec) -> LaunchdState:
    """Replace the process without administrator rights: end it, and launchd starts another."""

    before = service_state(spec)
    if not before.loaded:
        raise ServiceError(
            f"{spec.label} is not loaded — `obi {spec.name} start` shows how to install it."
        )
    if before.pid is not None:
        _signal(before.pid, signal.SIGTERM)
    started = time.monotonic()
    killed = False
    while (waited := time.monotonic() - started) < RESTART_WAIT:
        state = service_state(spec)
        if state.pid is not None and state.pid != before.pid:
            return state
        if state.pid is not None and not killed and waited > KILL_AFTER:
            _signal(state.pid, signal.SIGKILL)
            killed = True
        time.sleep(0.5)
    raise ServiceError(
        f"{spec.label} did not come back within {RESTART_WAIT:.0f}s — "
        f"launchd keeps trying; see `obi {spec.name} logs`."
    )


def _signal(pid: int, signum: signal.Signals) -> None:
    try:
        os.kill(pid, signum)
    except ProcessLookupError:
        pass  # it ended by itself; launchd is already starting the next one
    except PermissionError as exc:
        raise ServiceError(
            f"process {pid} belongs to another account — run this as the instance's account."
        ) from exc


def port_answers(bind: str, port: int) -> bool:
    """Whether anything accepts connections on the web server's port."""

    try:
        with socket.create_connection((_probe_host(bind), port), timeout=2.0):
            return True
    except OSError:
        return False


def listens_on(pid: int, port: int) -> bool:
    """Whether this account's process ``pid`` is the one listening on ``port``."""

    argv = ["/usr/sbin/lsof", "-nP", "-a", "-p", str(pid), f"-iTCP:{port}", "-sTCP:LISTEN", "-t"]
    try:
        proc = subprocess.run(argv, capture_output=True, text=True)
    except OSError:
        return True  # cannot tell: believe the health check
    return str(pid) in proc.stdout.split()


def detect_stray_listener() -> list[int]:
    """Best-effort PIDs of ``obi slack`` processes (excluding this one), via ``pgrep``.

    Used to warn before ``slack start`` (run before install, so any match is a hand-started
    listener that would double every answer). Any error yields ``[]`` — the warning is advisory.
    """

    try:
        proc = subprocess.run(["pgrep", "-f", "obi slack"], capture_output=True, text=True)
    except OSError:
        return []
    if proc.returncode != 0:
        return []
    self_pid = os.getpid()
    pids: list[int] = []
    for token in proc.stdout.split():
        candidate = _int_or_none(token)
        if candidate is not None and candidate != self_pid:
            pids.append(candidate)
    return pids


# --------------------------------------------------------------------------------------------------
# Liveness — web /healthz probe
# --------------------------------------------------------------------------------------------------


@dataclass
class WebLiveness:
    reachable: bool
    status: int | None

    @property
    def healthy(self) -> bool:
        return self.reachable and self.status == 200


def _probe_host(bind: str) -> str:
    return "127.0.0.1" if bind in ("", "0.0.0.0") else bind


def probe_web(bind: str, port: int, *, timeout: float = 2.0) -> WebLiveness:
    """``GET /healthz`` over HTTPS to the local server; self-signed cert ⇒ verification disabled."""

    host = _probe_host(bind)
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    conn = HTTPSConnection(host, port, timeout=timeout, context=ctx)
    try:
        conn.request("GET", "/healthz")
        resp = conn.getresponse()
        resp.read()
        return WebLiveness(reachable=True, status=resp.status)
    except (OSError, ssl.SSLError, TimeoutError):
        return WebLiveness(reachable=False, status=None)
    finally:
        conn.close()


# --------------------------------------------------------------------------------------------------
# Liveness — slack heartbeat
# --------------------------------------------------------------------------------------------------


@dataclass
class HeartbeatRecord:
    name: str
    pid: int
    connected: bool
    ts: float
    # feature 139: when the current ``connected`` value began. Absent in pre-139 files.
    since: float | None = None


class Heartbeat:
    """A service's liveness beacon: an atomically-written JSON file refreshed while running.

    ``obi slack status`` reads it to tell "actually connected" from "process alive but wedged",
    independent of DM traffic. Optional in the listener (absent ⇒ no file; tests unaffected).

    feature 139: the beacon carries the service's real connection state. A service that tracks
    one reports it through :meth:`set_connected`; a service that never calls it (the radio
    station) beats ``connected: true`` for as long as it runs, exactly as before.
    """

    def __init__(
        self,
        path: Path,
        *,
        name: str,
        interval: float = HEARTBEAT_INTERVAL,
        report_ttl: float | None = None,
    ) -> None:
        self._path = path
        self._name = name
        self._interval = interval
        # feature 139: with a TTL, "connected" is only beaten while set_connected() reports keep
        # arriving — if the service's own check loop stops, the beacon says so instead of
        # repeating its last good news forever. None (radio) ⇒ no expiry, the pre-139 behaviour.
        self._report_ttl = report_ttl
        self._reported_at = time.monotonic()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        # set_connected() runs on the service's thread while _loop beats on its own: the lock
        # keeps (state, since) consistent and the tmp-file write/replace from interleaving.
        self._lock = threading.Lock()
        self._connected = True
        self._since = time.time()

    def _write(self) -> None:
        """Write the current state. Caller holds ``_lock``."""

        self._path.parent.mkdir(parents=True, exist_ok=True)
        record = {
            "name": self._name,
            "pid": os.getpid(),
            "connected": self._connected,
            "ts": time.time(),
            "since": self._since,
        }
        tmp = self._path.with_name(self._path.name + ".tmp")
        tmp.write_text(json.dumps(record), encoding="utf-8")
        os.replace(tmp, self._path)  # atomic — status never reads a torn file

    def _set(self, connected: bool) -> bool:
        """Adopt ``connected``; True when that changed the state. Caller holds ``_lock``."""

        if connected == self._connected:
            return False
        self._connected = connected
        self._since = time.time()
        return True

    def start(self) -> None:
        with self._lock:
            self._connected = True
            self._since = time.time()
            self._reported_at = time.monotonic()
            self._write()
        self._thread = threading.Thread(target=self._loop, name="obi-heartbeat", daemon=True)
        self._thread.start()

    def set_connected(self, connected: bool) -> None:
        """Report the service's real connection state (feature 139).

        A change is written at once, so status is right within one caller poll rather than one
        beat; a repeat of the current state writes nothing and keeps ``since``.
        """

        with self._lock:
            self._reported_at = time.monotonic()
            if self._set(connected):
                # a transient filesystem error must never kill the listener
                with contextlib.suppress(OSError):
                    self._write()

    def _loop(self) -> None:
        while not self._stop.wait(self._interval):
            # a transient filesystem error must never kill the listener
            with self._lock, contextlib.suppress(OSError):
                if (
                    self._report_ttl is not None
                    and time.monotonic() - self._reported_at > self._report_ttl
                ):
                    self._set(False)  # the service stopped reporting: no longer vouch for it
                self._write()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
        with self._lock:
            self._set(False)
            with contextlib.suppress(OSError):
                self._write()


def read_heartbeat(path: Path) -> HeartbeatRecord | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    try:
        record = HeartbeatRecord(
            name=str(data["name"]),
            pid=int(data["pid"]),
            connected=bool(data["connected"]),
            ts=float(data["ts"]),
        )
    except (KeyError, TypeError, ValueError):
        return None
    since = data.get("since")
    # bool is an int subclass; a stray true/false is not a timestamp
    if isinstance(since, int | float) and not isinstance(since, bool):
        record.since = float(since)
    return record


@dataclass
class SlackLiveness:
    state: str  # "connected" | "wedged" | "disconnected" | "unknown"
    age_s: float | None
    # feature 139: how long a RUNNING service has been disconnected. Only set while the beacon
    # is fresh — a stopped service's last record says nothing about "for how long" worth showing.
    down_s: float | None = None


def interpret_heartbeat(
    record: HeartbeatRecord | None,
    *,
    now: float,
    stale_after: float = HEARTBEAT_STALE_AFTER,
) -> SlackLiveness:
    if record is None:
        return SlackLiveness(state="unknown", age_s=None)
    age = max(0.0, now - record.ts)
    if not record.connected:
        down_s: float | None = None
        if age <= stale_after and record.since is not None:
            down_s = max(0.0, now - record.since)
        return SlackLiveness(state="disconnected", age_s=age, down_s=down_s)
    if age > stale_after:
        return SlackLiveness(state="wedged", age_s=age)
    return SlackLiveness(state="connected", age_s=age)


# --------------------------------------------------------------------------------------------------
# Collector freshness (read-only view over the cron jobs)
# --------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class CollectorSpec:
    name: str
    rel_path: str  # relative to the obi state dir
    cadence_s: int


# The eleven documented cron collectors (README / crontab). Freshness = age of the log's last write.
COLLECTORS: tuple[CollectorSpec, ...] = (
    CollectorSpec("logs-sync", "logs-sync.log", 300),
    CollectorSpec("metrics", "metrics.log", 300),
    # 026: hourly at :25 (2026-09-03; was */5 through the summer — hourly is plenty for configs).
    CollectorSpec("configs", "configs.log", 3600),
    CollectorSpec("unifi-logs", "unifi-logs.log", 300),
    CollectorSpec("uisp-logs", "uisp-logs.log", 300),
    # 095: the dash minute cycle ABSORBS the icmp cron (same sweep in-process, same store);
    # the old `1-59/2 obi icmp run` crontab line is retired at enablement (quickstart §3).
    CollectorSpec("dash", "dash.log", 60),
    CollectorSpec("watch", "watch/cron.log", 3600),
    CollectorSpec("web-export", "web-export.log", 300),
    CollectorSpec("web-snapshot", "web-snapshot.log", 300),
    # 110: the hourly BRC weather snapshot (`17 * * * * obi weather run`); an internet fetch
    # on a flaky uplink goes stale routinely — this tile is where that shows (no watch pass).
    CollectorSpec("weather", "weather.log", 3600),
    # 112: the 5-minute BRC gate-traffic poll (`*/5 * * * * obi traffic run`); pre-event the
    # feed answers 403 — that is a recorded outcome, so the tile watches the CRON's liveness,
    # not the dashboard's willingness to publish (no watch pass).
    CollectorSpec("traffic", "traffic.log", 300),
)


@dataclass
class CollectorHealth:
    name: str
    age_s: float | None  # None ⇒ never run (log missing)
    cadence_s: int
    stale: bool


def collector_health(
    state_dir: Path | None = None,
    *,
    now: float | None = None,
    names: tuple[str, ...] | None = None,
) -> list[CollectorHealth]:
    """Read-only freshness of the cron collectors from their log mtimes. Never runs a collector.

    ``names`` (``[service] collectors``) limits it to the ones this instance runs; None ⇒ all.
    """

    base = state_dir if state_dir is not None else _state_dir()
    clock = now if now is not None else time.time()
    out: list[CollectorHealth] = []
    for c in COLLECTORS:
        if names is not None and c.name not in names:
            continue
        try:
            mtime = (base / c.rel_path).stat().st_mtime
        except OSError:
            out.append(CollectorHealth(c.name, None, c.cadence_s, stale=True))
            continue
        age = max(0.0, clock - mtime)
        # Generous: tolerate one skipped tick (3× cadence) plus a minute of slack.
        stale = age > c.cadence_s * 3 + 60
        out.append(CollectorHealth(c.name, age, c.cadence_s, stale=stale))
    return out
