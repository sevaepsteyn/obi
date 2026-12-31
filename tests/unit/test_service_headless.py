"""Headless services (feature 159): system launchd jobs that run as the instance's account.

obi never runs as root: these tests pin what it writes, what it asks an administrator to run, and
that restart needs neither.
"""

from __future__ import annotations

import plistlib
import signal
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from obi.cli.main import app
from obi.core import service as svc
from obi.core.config import ServiceSettings

HEADLESS = ServiceSettings(headless=True, instance="valley")
RUNNING = "state = running\npid = 99\nlast exit code = 0\n"


class FakeLaunchd:
    """``launchctl print`` answers from ``jobs``; any change to launchd is a failure."""

    def __init__(self) -> None:
        self.jobs: dict[str, str] = {}
        self.listeners: str = ""

    def __call__(self, argv: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        if argv[0].endswith("lsof"):
            return subprocess.CompletedProcess(argv, 0, self.listeners, "")
        assert argv[:2] == ["launchctl", "print"], f"obi must not run {argv}"
        text = self.jobs.get(argv[2])
        return subprocess.CompletedProcess(argv, 0 if text else 113, text or "", "")


@pytest.fixture
def launchd(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> FakeLaunchd:
    fake = FakeLaunchd()
    monkeypatch.setattr(svc, "is_macos", lambda: True)
    monkeypatch.setattr(svc.subprocess, "run", fake)
    monkeypatch.setattr(svc, "account_name", lambda: "obi2")
    monkeypatch.setattr(svc.os, "getuid", lambda: 777)
    monkeypatch.setattr(svc, "LAUNCH_AGENTS_DIR", tmp_path / "LaunchAgents")
    monkeypatch.setattr(svc, "LAUNCH_DAEMONS_DIR", tmp_path / "LaunchDaemons")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    (tmp_path / "LaunchAgents").mkdir()
    (tmp_path / "LaunchDaemons").mkdir()
    return fake


def _plan(tmp_path: Path, environment: dict[str, str] | None = None) -> svc.HeadlessPlan:
    return svc.plan_headless(
        svc.web_spec(HEADLESS),
        obi_exec=tmp_path / "obi",
        environment=environment or {},
        workdir=tmp_path,
    )


def _install(launchd: FakeLaunchd, tmp_path: Path) -> svc.ServiceSpec:
    """What the administrator's commands leave behind."""

    spec = svc.web_spec(HEADLESS)
    _plan(tmp_path)
    spec.plist_path.write_bytes(spec.draft_path.read_bytes())
    launchd.jobs["system/com.obi.valley.web"] = RUNNING
    return spec


# --- names ----------------------------------------------------------------------------------------


def test_without_settings_names_are_the_first_instances() -> None:
    for spec in svc.all_specs(ServiceSettings()):
        assert spec == svc.spec_for(spec.name)
        assert spec.label == f"com.obi.{spec.name}"
        assert spec.plist_path.parent == svc.LAUNCH_AGENTS_DIR


def test_instance_name_is_in_every_label(launchd: FakeLaunchd, tmp_path: Path) -> None:
    assert [s.label for s in svc.all_specs(HEADLESS)] == [
        "com.obi.valley.slack",
        "com.obi.valley.web",
        "com.obi.valley.radio",
        "com.obi.valley.incidents",
    ]
    assert svc.web_spec(HEADLESS).plist_path.parent == tmp_path / "LaunchDaemons"
    # headless defaults to the account name; a name alone keeps the login-session form
    assert svc.web_spec(ServiceSettings(headless=True)).label == "com.obi.obi2.web"
    named = svc.web_spec(ServiceSettings(instance="valley"))
    assert named.label == "com.obi.valley.web"
    assert named.plist_path.parent == tmp_path / "LaunchAgents"


def test_an_account_name_launchd_cannot_use_asks_for_an_instance(
    launchd: FakeLaunchd, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(svc, "account_name", lambda: "first.last")
    with pytest.raises(svc.ServiceError, match=r"\[service\] instance"):
        svc.web_spec(ServiceSettings(headless=True))


# --- install --------------------------------------------------------------------------------------


def test_plan_writes_a_draft_and_asks_for_an_administrator(
    launchd: FakeLaunchd, tmp_path: Path
) -> None:
    plan = _plan(tmp_path)
    spec = svc.web_spec(HEADLESS)
    assert not spec.plist_path.exists()
    assert plan.commands == [
        f"sudo install -o root -g wheel -m 644 {spec.draft_path} {spec.plist_path}",
        "sudo launchctl enable system/com.obi.valley.web",
        f"sudo launchctl bootstrap system {spec.plist_path}",
    ]
    assert spec.log_path.exists()  # made here, or launchd makes it as root
    plist = plistlib.loads(spec.draft_path.read_bytes())
    assert plist["UserName"] == "obi2"
    assert plist["RunAtLoad"] is True and plist["KeepAlive"] is True
    env = plist["EnvironmentVariables"]
    assert (env["HOME"], env["USER"]) == (str(Path.home()), "obi2")


def test_plan_is_done_once_installed_and_loaded(launchd: FakeLaunchd, tmp_path: Path) -> None:
    _install(launchd, tmp_path)
    plan = _plan(tmp_path)
    assert plan.commands == [] and plan.state.pid == 99


def test_a_changed_definition_is_reloaded(launchd: FakeLaunchd, tmp_path: Path) -> None:
    _install(launchd, tmp_path)
    commands = _plan(tmp_path, {"LANG": "C"}).commands
    assert [c.split()[1:3] for c in commands] == [
        ["install", "-o"],
        ["launchctl", "bootout"],
        ["launchctl", "enable"],
        ["launchctl", "bootstrap"],
    ]


def test_the_login_session_copy_is_retired_first(launchd: FakeLaunchd, tmp_path: Path) -> None:
    old = tmp_path / "LaunchAgents" / "com.obi.web.plist"
    old.write_bytes(b"x")
    launchd.jobs["gui/777/com.obi.web"] = RUNNING
    commands = _plan(tmp_path).commands
    assert commands[:2] == ["sudo launchctl bootout gui/777/com.obi.web", f"sudo rm {old}"]
    assert commands[-1].startswith("sudo launchctl bootstrap system ")


def test_a_name_another_account_uses_is_refused(launchd: FakeLaunchd, tmp_path: Path) -> None:
    svc.web_spec(HEADLESS).plist_path.write_bytes(plistlib.dumps({"UserName": "someone"}))
    with pytest.raises(svc.ServiceError, match="already belongs to the account 'someone'"):
        _plan(tmp_path)


def test_a_secret_in_the_environment_is_refused(launchd: FakeLaunchd, tmp_path: Path) -> None:
    with pytest.raises(svc.ServiceError, match="ANTHROPIC_API_KEY") as info:
        _plan(tmp_path, {"ANTHROPIC_API_KEY": "hunter2"})
    assert "hunter2" not in str(info.value)
    assert not svc.web_spec(HEADLESS).draft_path.exists()


# --- restart --------------------------------------------------------------------------------------


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    now = [0.0]
    monkeypatch.setattr(svc.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(svc.time, "sleep", lambda s: now.__setitem__(0, now[0] + s))
    return now


def test_restart_ends_the_process_and_waits_for_the_next(
    launchd: FakeLaunchd, clock: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    job = "system/com.obi.valley.web"
    launchd.jobs[job] = RUNNING
    sent: list[tuple[int, int]] = []

    def kill(pid: int, signum: int) -> None:
        sent.append((pid, signum))
        launchd.jobs[job] = "state = running\npid = 100\n"

    monkeypatch.setattr(svc.os, "kill", kill)
    assert svc.restart(svc.web_spec(HEADLESS)).pid == 100
    assert sent == [(99, signal.SIGTERM)]


def test_restart_kills_a_process_that_will_not_end(
    launchd: FakeLaunchd, clock: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    job = "system/com.obi.valley.web"
    launchd.jobs[job] = RUNNING

    def kill(pid: int, signum: int) -> None:
        if signum == signal.SIGKILL:
            assert clock[0] > svc.KILL_AFTER
            launchd.jobs[job] = "pid = 100\n"

    monkeypatch.setattr(svc.os, "kill", kill)
    assert svc.restart(svc.web_spec(HEADLESS)).pid == 100


def test_restart_of_a_job_between_runs_waits_for_launchd(
    launchd: FakeLaunchd, clock: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    job = "system/com.obi.valley.web"
    launchd.jobs[job] = "state = not running\nlast exit code = 1\n"
    monkeypatch.setattr(svc.os, "kill", lambda *_: pytest.fail("nothing to end"))

    def sleep(seconds: float) -> None:
        clock[0] += seconds
        if clock[0] > 5:
            launchd.jobs[job] = "pid = 100\n"

    monkeypatch.setattr(svc.time, "sleep", sleep)
    assert svc.restart(svc.web_spec(HEADLESS)).pid == 100


def test_restart_says_when_it_cannot(
    launchd: FakeLaunchd, clock: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    spec = svc.web_spec(HEADLESS)
    with pytest.raises(svc.ServiceError, match="not loaded"):
        svc.restart(spec)
    launchd.jobs["system/com.obi.valley.web"] = "last exit code = 1\n"
    with pytest.raises(svc.ServiceError, match="did not come back"):
        svc.restart(spec)
    launchd.jobs["system/com.obi.valley.web"] = RUNNING

    def refuse(*_: object) -> None:
        raise PermissionError

    monkeypatch.setattr(svc.os, "kill", refuse)
    with pytest.raises(svc.ServiceError, match="another account"):
        svc.restart(spec)


# --- the commands ---------------------------------------------------------------------------------


@pytest.fixture
def config(tmp_path: Path) -> Path:
    path = tmp_path / "config.toml"
    path.write_text(
        '[logs]\n[service]\nheadless = true\ninstance = "valley"\ncollectors = ["dash"]\n'
        f'[audit]\ndb_path = "{tmp_path / "audit.db"}"\npath = "{tmp_path / "audit.jsonl"}"\n'
    )
    path.chmod(0o600)
    return path


def _run(*args: str, config: Path) -> tuple[int, str]:
    result = CliRunner().invoke(app, [*args, "--scope", str(config)])
    return result.exit_code, " ".join(result.output.split())


def test_start_prints_the_commands_then_confirms(
    launchd: FakeLaunchd, config: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(svc, "resolve_obi_exec", lambda: tmp_path / "obi")
    monkeypatch.setattr(svc, "port_answers", lambda *_: True)
    code, out = _run("web", "start", config=config)
    assert code == 1
    assert "sudo launchctl bootstrap system " in out
    assert "port 8443 is already in use" in out

    spec = svc.web_spec(HEADLESS)
    spec.plist_path.write_bytes(spec.draft_path.read_bytes())
    launchd.jobs["system/com.obi.valley.web"] = RUNNING
    code, out = _run("web", "start", config=config)
    assert code == 0 and "running (pid 99)" in out and "sudo" not in out


def test_stop_changes_nothing_and_says_who_can(
    launchd: FakeLaunchd, config: Path, tmp_path: Path
) -> None:
    code, out = _run("web", "stop", config=config)
    assert code == 0 and "not installed" in out
    spec = _install(launchd, tmp_path)
    code, out = _run("web", "stop", config=config)
    assert code == 1
    assert "sudo launchctl bootout system/com.obi.valley.web" in out
    assert f"sudo rm {spec.plist_path}" in out
    assert spec.plist_path.exists()


def test_root_is_turned_away(
    launchd: FakeLaunchd, config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(svc.os, "geteuid", lambda: 0)
    for verb in ("start", "stop", "restart"):
        code, out = _run("web", verb, config=config)
        assert code == 1 and "without sudo" in out


def test_status_names_a_port_held_by_another_instance(
    launchd: FakeLaunchd, config: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install(launchd, tmp_path)
    monkeypatch.setattr(svc, "port_answers", lambda *_: True)
    monkeypatch.setattr(svc, "probe_web", lambda *_: svc.WebLiveness(True, 200))
    _, out = _run("web", "status", config=config)
    assert "port 8443 is in use by another program" in out
    assert "headless" in out
    assert "the installed command no longer exists" in out  # tmp_path/obi was never made

    launchd.listeners = "99\n"
    _, out = _run("web", "status", config=config)
    assert "healthy" in out


def test_only_this_instances_collectors_are_judged(
    launchd: FakeLaunchd, config: Path, tmp_path: Path
) -> None:
    _, out = _run("web", "status", config=config)
    assert "dash" in out and "logs-sync" not in out
    assert [h.name for h in svc.collector_health(tmp_path, names=("dash",))] == ["dash"]
