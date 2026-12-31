# Status dashboard (`obi dash`)

`obi dash` is one green/yellow/red board answering "is everything OK right now?". It is the fast, deterministic counterpart to the [watcher](./watcher.md)'s deeper hourly analysis: every read is read-only and no LLM is involved.

![The board in the browser: one tile per signal, maintenance shown but not alerting](../images/dashboard.png)

![The same board in the terminal with `obi dash tui`, one tile expanded](../images/dashboard-tui.png)

<sub>Screenshots from the demo: a fictional network, sanitized from real data.</sub>

## Signals

A 1-minute cycle collects and judges five alerting signals, plus the display-only mesh and lighting tiles:

| Signal | What it shows |
| --- | --- |
| **fleet** | Reachability and RTT of every RouterOS device and backhaul radio. UISP maintenance-flagged devices show yellow without tainting the rollup. |
| **netwatch** | Per-router netwatch state from live table reads: up/down plus loss derived from the test counters. A probe upgraded to `type=icmp` contributes real latency automatically. |
| **ping** | Reference latency to 8.8.8.8 / 1.1.1.1, measured *from* the border router. |
| **internet** | Uplink utilization in both directions vs provisioned capacity, from the 5-minute metrics store (labeled as such). |
| **pipeline** | Whether obi's own collectors are writing, and (with `[slack]` set) whether the Slack listener is connected. The `slack-listener` row turns red, and pages, once the listener has been down for 5 minutes. That's longer than the listener takes to restart itself, so an outage it fixes on its own never pages. A listener stopped with `obi slack stop` stays yellow. |

`stale` is a first-class state: it outranks green and never pages, so a dead feed can't leave a green wall.

## Setup

```toml
[dash]                          # presence + enabled opts in
enabled = true

[[dash.internet_links]]         # capacity is operator knowledge — no defaults
device = "aspen-internet-gw"
interface = "sfp-sfpplus5-uplink"
label = "uplink"
capacity_mbps = 2500

[dash.pager]
enabled = false                 # flip after a day of green board (needs the [slack] bot token)

[dash.mesh]                     # optional, display-only, never pages
# heard_yellow_after = "2h"     # tracked mesh node quiet this long -> yellow
# heard_red_after    = "12h"    # ... this long -> red
# fix_yellow_after   = "6h"     # newest recorded position older than this -> yellow
# read_interval      = "5m"     # how often the serial read happens

[dash.lighting]                 # optional, display-only, never pages
# timeout = 5.0                 # per-controller read deadline; defaults to [wled] timeout
```

```cron
* * * * * /path/to/.venv/bin/obi dash run >> ~/.local/state/obi/dash.log 2>&1
```

The dash cycle absorbs the ICMP collector cron: it runs the same sweep in-process and writes the same store. Installing its line replaces the old `1-59/2 … obi icmp run` entry; `obi icmp run` and `obi icmp status` stay for manual use.

## Reading the board

- `obi dash show` prints it once in the terminal ([picture](./cli.md#is-everything-ok)).
- `obi dash tui` keeps it open full-screen in the terminal, updating as each cycle writes. It reads the board file directly, so it works over SSH and with the web server down.
- The **DASH** widget in the [web workspace](./web.md), self-refreshing every 60 s.
- `?w=dash` as a full-screen wall display.

A board older than 3 minutes renders stale everywhere.

In the web widget and `obi dash tui`, a collapsed tile lists its first three problems and names what is in maintenance. A tile of three items or fewer, all healthy and none in maintenance, lists its items instead, so the ping and uplink numbers are always in view.

With [`[incidents]`](./incidents.md) on, `obi dash tui` shows open and unseen incidents above the board and rings the terminal's bell when a new one arrives.

Keys and mouse in `obi dash tui`:

| Input | Action |
| --- | --- |
| arrows or `h` `j` `k` `l` | select a tile |
| Enter or Space | expand or collapse it (expanded shows every item, with full details) |
| `a` | expand or collapse all |
| PgUp/PgDn, `K`/`J`, Home/End | scroll by page, by line, to either end |
| click | select a tile and expand or collapse it |
| mouse wheel | scroll |
| `i` | show the incident list, or go back to the board |
| `s` | mark the incidents as seen |
| `q` or Ctrl-C | quit |

While it's open, the terminal sends mouse clicks to obi. To select text, hold Option in iTerm2, Fn in Terminal.app, or Shift in most other terminals while dragging.

## Pager

The opt-in pager DMs red transitions within about a minute: one line per item, a recovery line when it clears, and mass events coalesced into a single message. Paging setup is covered in [../setup/paging.md](../setup/paging.md).

While the pager is enabled, `obi watch run` automatically skips its hourly ICMP pass (same store, already paged an hour earlier). That pass's baseline stays fresh, so turning the pager off resumes it cleanly.

## Display-only tiles: mesh and lighting

- **mesh**: whether the mesh radio is attached, how long since each tracked node was heard, and how old the newest recorded fix is. See [mesh.md](./mesh.md).
- **lighting**: each allowlisted WLED controller's reachability and current state. Reachable-but-off is green (a dark portal is a decision, not a fault); unreachable is yellow, never red, so lighting can't make `dash_status` report the network as red. See [lighting.md](./lighting.md).

Neither tile can alert. They are absent from the pager's signal list, and naming one in `[dash.pager] signals` is a config error, not a way to opt in.

The mesh tile never transmits: it reads the node table passively and position history from disk, never the locate path. Its serial read runs every `read_interval` (5 m) rather than every cycle, because the mesh port is exclusive-access and `obi mesh locate` needs it. Each tile is omitted entirely when its subsystem isn't configured.


## Status history

The board shows the present. Every state change on it is also kept, permanently, in `history.db` beside `board.json`:

```bash
uv run obi dash history                       # everything that changed in the last day
uv run obi dash history relay --since 3d      # one site, device or link
uv run obi dash history --since 2026-08-30T22:00 --until 2026-08-31T02:00
```

- Each line gives the time, the old and new state, and how long the old state lasted. Items already unhealthy when the window opened are listed first.
- Periods when the dashboard was not running are named: changes in them are unknown, not absent.
- Chat, the watcher and MCP clients search the same history through `status_history`. No device is contacted.
- If history cannot be written, the board and pager carry on, and the board shows a note.

## Maintenance mode

Things that are deliberately off (torn-down sites, a switched-off radio station, the portal lights) stay visible but stop alarming. Two sources are unioned into one effective set, honored by every alarm path: DASH tiles and overall state, `dash_status`, the pager, the status band, the watcher's passes and log window, and the radio station's DMs.

1. **UISP's own flag.** Mark a device *Maintenance* in the UISP controller and obi picks it up from the snapshot on the next cycle (cached through snapshot gaps). The flag also covers the router-side netwatch probe of the same link (`aspen-ptp-cedar-11` ⇒ `aspen-cedar-11`), but never spreads to the rest of the site.
2. **The config declaration**, for everything UISP doesn't manage (gateways, APs, netwatch, whole subsystems):

```toml
[maintenance]
reason     = "post-season teardown"
sites      = ["aspen", "oak"]                    # whole name tokens: aspen-gw, birch-ptp-oak-60,
                                                 # cedar-gw→cedar-oak-11 — never oakmont-gw
uisp_sites = ["Valley - Aspen", "Valley - Oak"]  # UISP outage events are keyed by SITE name
signals    = ["radio", "mesh", "lighting"]       # radio = the walkie-talkie station's DMs
# devices  = ["dogwood-gw"]                      # exact identities, for one-offs
```

Effects of a match:

- The item is labeled `maintenance` and shown, but excluded from its tile's rollup, the board's overall state, the status band and the pager.
- If the item was already paged, its incident is closed without a recovery message, and the closure is audited.
- The watcher skips matched items at the same point its `ignore_*` lists apply.

There is no expiry, so obi keeps the declaration in sight:

- `obi dash show`, the web DASH widget and every `dash_status` answer carry a `MAINT:` line naming it.
- Any entry that matches nothing (a typo like `shorline`) is called out.
- Every change to the effective set is audited.

To leave maintenance, delete the entry. The next cycle re-evaluates the item normally, so something still down pages once, as a fresh outage.

- No restart is needed: dash and watch re-read config every run, and the radio station re-reads `[maintenance]` each time it would send a DM.
- The section is parsed strictly: an unknown key or signal is a config error (exit 2), not a silent no-op.
- If the radio station can't read the section, it sends the DM anyway.
