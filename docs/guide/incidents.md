# Incidents

`obi incidents` groups failures into incidents: one dead relay is one entry, with the site it
started at and the sites cut off behind it. In the `silent` stage it only records. In the
`alongside` stage it also sends you one Slack thread per incident. Neither asks a model or changes any
other alert.

```toml
[incidents]
stage = "silent"                               # or "alongside": also send messages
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
| `obi incidents show INC-0042` | evidence, and what would have been sent |
| `obi incidents replay --since 7d` | the same rules over stored logs; sends nothing |
| `obi incidents replay --since 60d --save` | keeps them as past outages, for "8th time in 30 days" |
| `obi incidents pause` / `resume` | stop and restart the messages at once; recording goes on |

**Messages** (`alongside`; needs `[slack]`). A direct message to the watcher's recipient, or to
`[incidents] slack_user`. The first message always shows the present state and is edited in place. You
are notified only when something opens, spreads, gets a logged cause, recovers, fails again, or is
still down after 1 hour and then every 12. An outage is over when nothing is cut off any more; a
spare link that stayed down is named and gets its own incident. If Slack cannot be reached, messages
wait and arrive as one with the present state, and the dashboard's `incidents` item turns yellow after ten
minutes. At most 30 are sent per hour. Reply in the thread to ask obi about it.

**When obi itself cannot see.** If none of the home site's routers answer obi and no live line
arrives, no device is called down. The time is recorded with its reason: obi asleep, no internet,
the tunnel down, or home offline (the UISP controller, when configured, tells the last two apart).
Afterwards the logs of that time are read in order, so what really failed is still recorded with
its own times.

Records are in `~/.local/state/obi/incidents.db` and are never pruned.
