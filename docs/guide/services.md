# Running obi's daemons (launchd)

obi has two always-on processes: the Slack listener (`obi slack run`) and the web server (`obi web serve`). On macOS, obi's own commands supervise each with launchd, so it restarts on crash and returns after a reboot without hand-editing a plist.

```bash
obi web start            # install + load a LaunchAgent (RunAtLoad + KeepAlive), start now
obi slack start          # same for the listener (--no-login skips start-at-login)
obi web status           # launchd state + live /healthz probe + cron-collector freshness
obi slack status         # launchd state + listener heartbeat + collector freshness
obi web restart          # kickstart -k after a deploy
obi web stop             # bootout — NOT restarted until the next `start`
obi web logs --follow    # tail ~/.local/state/obi/web-serve.log
```

## Behaviour

- **Supervision.** `start` writes `~/Library/LaunchAgents/com.obi.<name>.plist`, loads it into your user session and points stdout/stderr at the existing log. `KeepAlive` restarts on crash; `RunAtLoad` starts at login unless `--no-login`.
- **Liveness.** `web status` runs a live `GET /healthz` (200 = healthy). `slack status` reads the listener's heartbeat, which records the real state of its Slack connection: *connected*, *not connected (for 40s)*, or *possibly wedged* when the heartbeat itself has stopped. If the listener's own connection check stops running, the heartbeat stops vouching for it within 15 seconds. Both also show the eleven cron collectors' freshness.
- **A deaf listener restarts itself.** The listener checks its Slack connection every 5 seconds. Short drops are repaired in place. If the connection stays down for 2 minutes, the listener logs `slack connection not restored; exiting for supervisor restart`, gives answers in progress up to a minute to post, and exits with status 4; `KeepAlive` then starts a fresh one. Messages sent while it was disconnected are not replayed, so send them again.
- **What the listener's log shows.** One `slack connection lost` line per outage, then either `slack connection restored` (with `down_s`) or the exit line. Warnings and errors from the Slack client library appear as JSON lines whose `logger` starts with `slack_sdk`. `launchctl print gui/$(id -u)/com.obi.slack` shows `last exit code = 4` after a self-restart (3 means Slack or the chat model was unavailable at startup, 2 a config error).
- **No secrets in the plist.** Daemons read `~/.config/obi/config.toml` at runtime; the plist only sets `PATH`. If your API key lives in the environment rather than `[chat]`, add it under `[service].environment`.
- **Primary checkout only.** `start` refuses a daemon whose `obi` lives in a feature worktree (`~/src/obi-worktrees/…`). Override with `--exec`.
- **Cutover.** If a listener is already running from a hand-typed `nohup obi slack`, stop it first (`obi slack start` warns you) so two listeners don't run.

## Headless: services that run with nobody logged in

The form above belongs to a login session, so it stops when that account is not logged in at the screen. For an account nobody logs in to, such as a [second instance](../setup/second-instance.md), set:

```toml
[service]
headless = true
instance = "second"   # goes into every service name; default: the account name
```

The same commands then manage a system launchd job, `/Library/LaunchDaemons/com.obi.<instance>.<name>.plist`, that starts at boot and runs as the instance's account.

- **`start`** needs an administrator once. obi itself never runs as root: it writes the definition into `~/.local/state/obi/service/` and prints the `sudo` commands that install it (exit code 1 while something is left to do). Run `start` again afterwards to confirm. It prints commands again only if the definition has changed. If a login-session copy of the service exists, the commands remove it first, so two never run together.
- **`restart`**, **`status`** and **`logs`** need no administrator. `restart` ends the service's process and waits for launchd to start the next one, which can take 10 seconds.
- **`stop`** changes nothing and prints the commands that remove the service, because launchd would start it again.
- `status` also says when another program holds the web port, and when the installed `obi` no longer exists.
- The definition is readable by every account on the Mac, so `start` refuses an `environment` entry whose name looks like a secret. Put the value in its own config section.
- On a Mac with FileVault, nothing starts after a power cut until someone unlocks the disk.

## Config

```toml
# [service]
# run_at_login = true   # default RunAtLoad for `start` (--login/--no-login override)
# environment = { }     # extra env for the daemons (only if a secret lives in env)
# headless = false      # true: system launchd jobs that need no login
# instance = "second"   # part of each service name; default none (headless: the account name)
# collectors = ["dash", "configs"]   # the cron collectors this instance runs (default: all);
#                                    # status and the dashboard ignore the others
```

## Limits

- Log rotation is not handled; the daemon logs are tiny.
- Cron jobs stay on cron. This only supervises the two persistent daemons and *reads* the collectors' freshness.

See also: [chat.md](./chat.md) (Slack listener), [web.md](./web.md) (web server), [second-instance.md](../setup/second-instance.md) (another network on the same Mac).
