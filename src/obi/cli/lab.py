"""``obi lab`` — a virtual copy of part of the routed network (feature 157).

A thin adapter over :mod:`obi.core.lab`. It reads config backups and the inventory, and talks to
lab routers only; see specs/157-network-lab/contracts.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any

import typer
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from obi.core.config import Config, ConfigError, default_config_path, load_config
from obi.core.lab import runner
from obi.core.lab.convert import Conversion, convert
from obi.core.lab.images import ImageError, clean_version
from obi.core.lab.topology import RouterConfig, Topology, build
from obi.core.models import AuditOutcome, AuditRecord

lab_app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help=(
        "A virtual lab of the routed network, built from the config backups. It has no "
        "connection to the real network."
    ),
)

ConfigOpt = Annotated[Path | None, typer.Option("--config", help="Path to config.toml.")]
Devices = Annotated[list[str], typer.Argument(help="Routers to include, by name.")]
RosOpt = Annotated[
    list[str] | None,
    typer.Option(
        "--ros", help="RouterOS version: 7.21.5 for all, or router=7.21.5; can be repeated."
    ),
]
NeighborsOpt = Annotated[
    bool, typer.Option("--neighbors", help="Add every router with a direct link to these.")
]
LinkArg = Annotated[str, typer.Argument(help="Link number or name from `obi lab status`.")]

_out = Console()
_err = Console(stderr=True)


def _load(path: Path | None) -> Config:
    try:
        return load_config(path or default_config_path())
    except ConfigError as exc:
        _err.print(f"[red]config error:[/red] {escape(str(exc))}")
        raise typer.Exit(code=2) from exc


@contextmanager
def _action(
    config_path: Path | None, action: str, target: str, params: dict[str, Any]
) -> Iterator[None]:
    """Record the action with its outcome, and turn a lab error into a message."""

    from obi.core.audit import AuditTrail

    trail = AuditTrail(_load(config_path).audit_path)

    def record(outcome: AuditOutcome, detail: str | None = None) -> None:
        trail.record(
            AuditRecord(
                timestamp=datetime.now(UTC),
                action=f"lab.{action}",
                target=target,
                reason="operator command (virtual lab)",
                outcome=outcome,
                params=params,
                detail=detail,
            )
        )

    try:
        yield
    except (runner.LabError, ImageError) as exc:
        record(AuditOutcome.ERROR, str(exc))
        _err.print(f"[red]{escape(str(exc))}[/red]")
        raise typer.Exit(code=1) from exc
    except BaseException as exc:
        record(AuditOutcome.ERROR, type(exc).__name__)
        raise
    record(AuditOutcome.OK)


def _plan(
    config: Config, devices: list[str], ros: list[str] | None, neighbors: bool = False
) -> tuple[Topology, dict[str, Conversion], dict[str, str]]:
    from obi.core import configstore

    if config.configs is None:
        _err.print("[red]no config backups: the \\[configs] section is not set up[/red]")
        raise typer.Exit(code=2)
    repo = config.configs.repo_path
    everyone = {}
    for stored in configstore.coverage(repo):
        text = configstore.current_content(repo, stored.identity)
        if text is not None:
            everyone[stored.identity] = RouterConfig.parse(stored.identity, text)
    missing = [name for name in devices if name not in everyone]
    if missing:
        _err.print(f"[red]no config backup for {escape(', '.join(missing))}[/red]")
        raise typer.Exit(code=2)
    names = list(dict.fromkeys(devices))
    if neighbors:
        chosen = [everyone[name] for name in names]
        around = {s.outside for s in build(chosen, everyone).skipped if s.outside}
        names += sorted(around - set(names))
    recorded = _recorded_versions(config)
    for_all, by_name = _wanted_versions(ros or [], names)
    versions = {}
    for name in names:
        version = by_name.get(name) or for_all or recorded.get(name)
        if version is None:
            _err.print(f"[red]the inventory has no version for {escape(name)}; use --ros[/red]")
            raise typer.Exit(code=2)
        try:
            versions[name] = clean_version(version)
        except ImageError as exc:
            _err.print(f"[red]{escape(str(exc))}[/red]")
            raise typer.Exit(code=2) from exc
    chosen = [everyone[name] for name in names]
    return build(chosen, everyone), {cfg.name: convert(cfg) for cfg in chosen}, versions


def _wanted_versions(given: list[str], names: list[str]) -> tuple[str | None, dict[str, str]]:
    for_all = None
    by_name = {}
    for item in given:
        name, separator, version = item.partition("=")
        if not separator:
            for_all = item
        elif name in names:
            by_name[name] = version
        else:
            _err.print(f"[red]--ros {escape(item)}: {escape(name)} is not in the lab[/red]")
            raise typer.Exit(code=2)
    return for_all, by_name


def _recorded_versions(config: Config) -> dict[str, str]:
    from obi.core import inventory

    roster = inventory.load(config.inventory_path)
    entries = roster.entries if roster else []
    return {e.identity: e.version for e in entries if e.identity and e.version}


def _show_plan(
    topology: Topology, conversions: dict[str, Conversion], versions: dict[str, str]
) -> None:
    routers = Table(title="Routers", title_justify="left")
    for column in ("Router", "RouterOS", "Ports", "Lines to load", "Left out", "Memory"):
        routers.add_column(column)
    for name, conversion in conversions.items():
        reasons = Counter(reason for _, reason in conversion.left_out)
        routers.add_row(
            name,
            versions[name],
            str(len(conversion.ports)),
            str(len(conversion.commands)),
            ", ".join(f"{reason} {count}" for reason, count in reasons.items()) or "none",
            f"{runner.total_cost_mb([len(conversion.ports)])} MB",
        )
    _out.print(routers)
    links = Table(title="Links", title_justify="left")
    for column in ("#", "Link", "One end", "Other end", "Note"):
        links.add_column(column, overflow="fold")
    for number, link in enumerate(topology.links, start=1):
        ends = []
        for end in link.ends:
            tag = f" VLAN {end.attachment.vlan}" if end.attachment.vlan is not None else ""
            ends.append(f"{end.address}\n{'/'.join(end.attachment.ports)}{tag}")
        switched = any(end.attachment.vlan is not None for end in link.ends)
        links.add_row(str(number), link.name, *ends, "switches in between left out" * switched)
    _out.print(links)
    outside: dict[str, list[str]] = {}
    for skipped in topology.skipped:
        if skipped.outside:
            outside.setdefault(skipped.router, []).append(skipped.outside)
    for name, others in outside.items():
        _out.print(f"{escape(name)} also has links to routers not chosen: {', '.join(others)}")
    for skipped in topology.skipped:
        if skipped.outside:
            continue
        _out.print(
            f"[yellow]no link[/yellow] {escape(skipped.router)} {escape(skipped.interface)} "
            f"({skipped.address}): {escape(skipped.reason)}"
        )
    total = runner.total_cost_mb([len(c.ports) for c in conversions.values()])
    _out.print(
        f"Needs about {total / 1024:.1f} GB of this machine's "
        f"{runner.host_memory_mb() / 1024:.0f} GB."
    )


@lab_app.command("plan")
def plan(
    devices: Devices,
    ros: RosOpt = None,
    neighbors: NeighborsOpt = False,
    config: ConfigOpt = None,
) -> None:
    """Show what a lab of these routers would contain. Starts nothing."""

    _show_plan(*_plan(_load(config), devices, ros, neighbors))


@lab_app.command("up")
def up(
    devices: Devices,
    ros: RosOpt = None,
    neighbors: NeighborsOpt = False,
    force: Annotated[bool, typer.Option("--force", help="Ignore the memory limit.")] = False,
    config: ConfigOpt = None,
) -> None:
    """Start the lab and load each router's backed-up config."""

    topology, conversions, versions = _plan(_load(config), devices, ros, neighbors)
    _show_plan(topology, conversions, versions)
    with _action(config, "up", ",".join(conversions), {"versions": versions, "force": force}):
        lab = runner.up(
            conversions, versions, topology.links, force=force, say=lambda m: _err.print(escape(m))
        )
    for node in lab.nodes.values():
        _out.print(
            f"{escape(node.name)}: {node.loaded} lines loaded, {node.left_out} left out, "
            f"{len(node.failed)} failed"
        )
        for line, answer in node.failed:
            _out.print(f"  [red]failed[/red] {escape(line[:140])}\n         {escape(answer)}")
    _out.print("Lab is up. Adjacencies take up to a minute: `obi lab status`.")


@lab_app.command("status")
def status() -> None:
    """Show the lab's routers and links."""

    try:
        lab = runner.load()
        states = runner.link_states(lab)
    except runner.LabError as exc:
        _err.print(f"[red]{escape(str(exc))}[/red]")
        raise typer.Exit(code=1) from exc
    for node in lab.nodes.values():
        power = "[green]on[/green]" if runner.alive(lab, node) else "[red]off[/red]"
        _out.print(f"{escape(node.name)}  {power}  RouterOS {node.version}")
    if not runner.wire_alive(lab):
        _out.print("[red]the wire has stopped: no link works; restart the lab[/red]")
    faults = runner.faults(lab)
    table = Table()
    for column in ("#", "Link", "OSPF", "BFD", "Fault"):
        table.add_column(column, overflow="fold")
    for number, link in enumerate(lab.links, start=1):
        ends = states[link["name"]]
        table.add_row(
            str(number),
            link["name"],
            " / ".join(state["ospf"] for state in ends.values()),
            " / ".join(state["bfd"] for state in ends.values()),
            _describe(faults.get(link["name"], {})),
        )
    _out.print(table)


def _describe(fault: dict[str, Any]) -> str:
    parts = []
    if fault.get("cut"):
        parts.append(f"cut at {', '.join(fault['cut'])}")
    if fault.get("mute"):
        parts.append(f"silent from {', '.join(fault['mute'])}")
    units = {"delay": "ms delay", "jitter": "ms jitter", "loss": "% loss", "rate": " Mbit/s"}
    parts += [f"{fault[key]:g}{unit}" for key, unit in units.items() if fault.get(key)]
    return ", ".join(parts)


@lab_app.command("run")
def run(
    device: Annotated[str, typer.Argument(help="Lab router.")],
    command: Annotated[str, typer.Argument(help="RouterOS command, quoted.")],
    config: ConfigOpt = None,
) -> None:
    """Run a RouterOS command on a lab router, never on the real one."""

    with _action(config, "run", device, {"command": command}):
        lab = runner.load()
        router = runner.Router(lab.node(device), lab.password)
        try:
            output = router.run(command)
        finally:
            router.close()
    typer.echo(output)


@lab_app.command("cut")
def cut(
    link: LinkArg,
    end: Annotated[str | None, typer.Option("--end", help="Only this router's end.")] = None,
    silent: Annotated[
        bool, typer.Option("--silent", help="Drop what is sent (by --end), but keep the port up.")
    ] = False,
    config: ConfigOpt = None,
) -> None:
    """Break a link."""

    with _action(config, "cut", link, {"end": end, "silent": silent}):
        lab = runner.load()
        dropped = runner.cut(lab, link, end=end, silent=silent)
        name = lab.link(link)["name"]
    detail = (
        f"port down on {', '.join(dropped)}"
        if dropped
        else "ports stay up; only protocol timers will notice"
    )
    _out.print(f"{escape(name)}: cut, {detail}")


@lab_app.command("slow")
def slow(
    link: LinkArg,
    delay: Annotated[float | None, typer.Option(min=0, help="Milliseconds, each way.")] = None,
    jitter: Annotated[float | None, typer.Option(min=0, help="Plus or minus ms.")] = None,
    loss: Annotated[float | None, typer.Option(min=0, max=100, help="Percent, each way.")] = None,
    rate: Annotated[float | None, typer.Option(min=0, help="Mbit/s, each way.")] = None,
    config: ConfigOpt = None,
) -> None:
    """Degrade a link in both directions."""

    given = {"delay": delay, "jitter": jitter, "loss": loss, "rate": rate}
    values = {key: value for key, value in given.items() if value is not None}
    if not values:
        _err.print("[red]give at least one of --delay, --jitter, --loss, --rate[/red]")
        raise typer.Exit(code=2)
    with _action(config, "slow", link, dict(values)):
        lab = runner.load()
        runner.slow(lab, link, values)
        name = lab.link(link)["name"]
    _out.print(f"{escape(name)}: {_describe(values)}")


@lab_app.command("heal")
def heal(link: LinkArg, config: ConfigOpt = None) -> None:
    """Undo cut and slow on a link."""

    with _action(config, "heal", link, {}):
        runner.heal(runner.load(), link)
    _out.print("healed")


@lab_app.command("power")
def power(
    device: Annotated[str, typer.Argument(help="Lab router.")],
    state: Annotated[str, typer.Argument(help="on or off")],
    config: ConfigOpt = None,
) -> None:
    """Cut or restore a lab router's power."""

    if state not in ("on", "off"):
        _err.print("[red]say on or off[/red]")
        raise typer.Exit(code=2)
    with _action(config, "power", device, {"state": state}):
        runner.power(runner.load(), device, state == "on")
    _out.print(f"{escape(device)}: {state}")


@lab_app.command("upgrade")
def upgrade(
    device: Annotated[str, typer.Argument(help="Lab router.")],
    version: Annotated[str, typer.Argument(help="RouterOS version to install.")],
    lines: Annotated[bool, typer.Option("--lines", help="Show every changed config line.")] = False,
    config: ConfigOpt = None,
) -> None:
    """Upgrade a lab router in place and compare the lab before and after.

    Exits 1 when something was lost.
    """

    from obi.core.lab.compare import compare

    with _action(config, "upgrade", device, {"version": version}):
        before, after, away = runner.upgrade(
            runner.load(), device, version, say=lambda m: _err.print(escape(m))
        )
    result = compare(before, after)
    _out.print(
        f"{escape(device)}: RouterOS {before.version} → {after.version}, away {away:.0f} s "
        "(real hardware differs)"
    )
    _out.print(
        f"Links up: {before.links_up()} → {after.links_up()}.  "
        f"Active routes on all routers: {before.route_count()} → {after.route_count()}."
    )
    if result.changes:
        _out.print("Config rewritten by RouterOS:")
        for change in result.changes:
            _out.print(f"  {change.count} × {escape(change.menu)}: {escape(change.what)}")
            if lines:
                for line in change.lines:
                    _out.print(f"      {escape(line)}")
    else:
        _out.print("Config unchanged.")
    for problem in result.problems:
        _out.print(f"[red]lost[/red] {escape(problem)}")
    if result.problems:
        raise typer.Exit(code=1)
    _out.print("[green]Nothing lost.[/green] Not covered: hardware, optics, LACP, and firmware.")


@lab_app.command("down")
def down(config: ConfigOpt = None) -> None:
    """Stop the lab and delete its disks."""

    with _action(config, "down", "lab", {}):
        runner.down(runner.load())
    _out.print("lab stopped")
