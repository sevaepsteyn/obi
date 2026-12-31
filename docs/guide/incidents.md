# Incidents

`obi incidents` groups failures into incidents: one dead relay is one entry, with the site it
started at and the sites cut off behind it. In the `silent` stage it only records. In the
`alongside` stage it also sends you one Slack thread per incident, besides every other alert. In the
`fold` stage the thread replaces the dashboard and watcher messages about the same failure. No stage asks
a model.

```toml
[incidents]
stage = "silent"                               # or "alongside", or "fold"
home_site = "hub"                              # default: the site of [dash] ping_router
live_log = "/var/log/network/messages.log"     # the collector's combined file
live_collectors = ["collector-1.example.net"]
ssh_user = "reader"
```

Without the section the feature is off. Without `live_collectors` it still works, but events arrive
with the log sync, up to five minutes later.

| Command | Does |
|---|---|
| `obi incidents start` / `stop` / `restart` / `logs` | the supervised service |
| `obi incidents status` | is it recording, can it see the network, which logs it follows |
| `obi incidents list [name] --since 7d` | recorded incidents; `--brief` adds very short drops |
| `obi incidents inbox` (`--seen`) | what is down and what nobody has seen yet; `--seen` marks it as seen |
| `obi incidents devices` (`--test`, `--remove ID`) | the phones and browsers that get push notifications |
| `obi incidents show INC-0042` | evidence, messages, and the other alerts it replaced |
| `obi incidents replay --since 7d` | the same rules over stored logs; sends nothing |
| `obi incidents replay --since 60d --save` | keeps them as past outages, for "8th time in 30 days" |
| `obi incidents pause` / `resume` | stop and restart the messages at once; recording goes on |

**Home routers.** Customers' routers that share a name pattern are not sites of the network. Say which
site they hang off:

```toml
[[incidents.homes]]
match = "home-gw-*"
behind = "relay"
```

One that fails alone is a small incident of its own, reported after five minutes. Those that fail within a
minute of each other are one incident, "5 home routers behind relay are down". When the site itself fails,
they are listed behind it, and it counts as back without waiting for the last of them.

**The inbox** (every stage, no Slack needed). The **INC** window of the [web workspace](./web.md) lists the
last 30 days, and the bar shows how many incidents have news nobody has seen. Opening an incident marks
it as seen, for everyone who uses this obi; a recovery or a new failure makes it new again. The window's
`alerts` button turns on a sound and a desktop notification in that browser, which work only while obi is
open in it. `obi dash tui` shows the same above the board and rings the terminal's bell. The inbox does not
replace any other alert, and nothing is withheld because of it.

**Push notifications** (every stage; off until you add this section). They reach a phone or computer with
obi closed:

```toml
[incidents.push]
contact = "https://obi.example.net"   # or "mailto:…": shown to the push service, which requires it
```

After `obi incidents restart` and `obi web restart`, the INC window has a *push to this device* button.
The device gets a greeting, then one notification per incident, replaced as the incident changes.
The browser must trust the certificate of the address you open: obi's own self-signed one is not enough.
On an iPhone or iPad, first use Share, then Add to Home Screen, and turn push on from there. The text is
encrypted for the device; Apple, Google, Mozilla or Microsoft deliver it without being able to read it.
Both obi and the device need internet, so push cannot tell you about an internet outage at obi's own
site until it is over, nor that obi itself has stopped. `obi incidents pause` pauses push too.

To check it, run `obi incidents devices --test`: every device gets the greeting again. To stop one device,
use its button or `--remove ID`; to stop all, delete the section and restart both services. The signing key
`push-key.pem` is created next to the incident database. If it is lost, turn push off and on again on each
device.

**Messages** (`alongside` and `fold`; need `[slack]`). A direct message to the watcher's recipient, or to
`[incidents] slack_user`. The first message always shows the present state and is edited in place. You
are notified only when something opens, spreads, gets a logged cause, recovers, fails again, or is
still down after 1 hour and then every 12. An outage is over when nothing is cut off any more; a
spare link that stayed down is named and gets its own incident. If Slack cannot be reached, messages
wait and arrive as one with the present state, and the dashboard's `incidents` item turns yellow after ten
minutes. At most 30 are sent per hour. Reply in the thread to ask obi about it.

**Folding** (`fold`). A dashboard message about a device or link, and a watcher finding that one is silent
or down, is not sent when an open incident you have received covers it. It is recorded with the incident
instead. A failure no incident covers is sent after two minutes; a spare link, which the incidents
announce after five minutes, after at most eight. If the service is stopped, stuck, paused or cannot
deliver, every alert is sent as before. The dashboard itself always shows every device, and pages to
other people are never changed.

**Standing faults.** A link that has been down for six hours without cutting anything off keeps its own
incident. An outage of its site later is a separate one.

**When obi itself cannot see.** If none of the home site's routers answer obi and no live line
arrives, no device is called down. The time is recorded with its reason: obi asleep, no internet,
the tunnel down, or home offline (the UISP controller, when configured, tells the last two apart).
Afterwards the logs of that time are read in order, so what really failed is still recorded with
its own times.

Records are in `~/.local/state/obi/incidents.db` and are never pruned.
