# The command line

Everything obi knows is available from the terminal. This page is a tour; each section links to the guide with the details.

<sub>Screenshots from the demo: a fictional network, sanitized from real data.</sub>

## Two kinds of command

- **Stored data** (`obi dash`, `logs query`, `metrics history`, `health status`, `configs`, `incidents list`, `store search`, `audit`): read what the scheduled collectors already saved. They answer at once, touch no device, and work offline.
- **Live reads** (`obi status`, `routeros status`, `uisp status`, `uisp links`, `unifi status`, `siklu status`, `metrics live`): ask the devices or controllers right now, read-only.

Common options:

- `--json` prints machine-readable output instead of a table, for `jq` and scripts.
- `--since` and `--until` take a lookback (`1h`, `2d`) or an ISO date/time.
- `--help` works on every command and group: `obi logs --help`, `obi logs query --help`.

If you run obi from its checkout, put `uv run` in front: `uv run obi dash tui`.

## Is everything OK?

`obi dash tui` keeps the status board open full-screen. Select a tile with the arrow keys or the mouse and expand it to see every item. Guide: [dashboard.md](./dashboard.md).

![obi dash tui: the status board full-screen, with the pipeline tile expanded](../images/dashboard-tui.png)

`obi dash show` prints the same board once, and `obi dash show --json` hands it to a script.

![obi dash show: one row per tile, with what needs attention](../images/cli-dash.png)

## How is the hardware?

`obi health status` lists the newest temperature, CPU, memory, optics and power-supply readings, with threshold breaches first. Add `--device <name>` for every reading of one device. Guide: [metrics.md](./metrics.md).

![obi health status: two breaching devices at the top of the fleet table](../images/cli-health.png)

## How is the wifi?

`obi unifi detail` shows every access point and switch right now: traffic, clients, how busy each channel is, and what is on each switch port. Add part of a name for one device. Guide: [vendors.md](./vendors.md#unifi).

![obi unifi detail: a switch with its ports, then its access points](../images/cli-unifi-detail.png)

`obi unifi query` answers narrower questions, such as who is connected, who failed to join, and what changed: `obi unifi query connection_problems`.

## What happened?

`obi logs query` searches device syslog, UniFi events and UISP events together. Filter by host, severity, text, source and time. Guide: [logs.md](./logs.md).

![obi logs query: every "link down" in the last two days](../images/cli-logs.png)

`obi metrics history` shows how a metric moved: counters as rates, gauges as they are. Guide: [metrics.md](./metrics.md).

![obi metrics history: a day of uplink traffic and router CPU as sparklines](../images/cli-metrics.png)

`obi dash history` lists every state change on the status board, including outages that are already over: `obi dash history relay --since 3d` narrows it to one site, device or link. Guide: [dashboard.md](./dashboard.md#status-history).

`obi incidents list` groups failures into incidents, so one dead relay is one entry, and `obi incidents show INC-0042` gives the evidence. It needs an `[incidents]` section in the config. Guide: [incidents.md](./incidents.md).

For syslog and audit records old enough to have been archived, use `obi store search logs "link down" --since 2026-08-25`. Guide: [stores.md](./stores.md).

## What changed?

`obi configs history` lists a router's config changes, and `obi configs diff` shows the latest one, or everything since a point in time (`--since 1w`). Secrets are redacted before anything is stored. Guide: [config-backup.md](./config-backup.md).

![obi configs history and diff: change points, then the redacted diff](../images/cli-config.png)

## What did obi do?

`obi audit` answers for obi itself: every device command, tool call and model call. Guide: [audit.md](./audit.md).

![obi audit stats and list: a day of activity, then the watcher's tool calls](../images/cli-audit.png)

## Or just ask

`obi chat "which uplink was busiest today?"` puts the same questions in plain language. Guide: [chat.md](./chat.md).
