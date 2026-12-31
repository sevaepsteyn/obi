# A second instance on the same Mac

One obi instance watches one network. To watch another, give it its own macOS account: obi keeps all config and data under the account's home folder, so the two share nothing. This guide uses the account `obi2`, the instance name `second` and web port 8444. Run each step as `obi2` unless it says **administrator**.

## 1. The account (administrator)

```bash
sudo sysadminctl -addUser obi2 -fullName "obi second" -password -   # asks for a password
sudo createhomedir -c -u obi2                                       # sysadminctl may not create it
```

The account needs no administrator rights and nobody has to log in to it at the screen. Reach it with `sudo -iu obi2`, or over SSH: turn on **System Settings → General → Sharing → Remote Login** and put your public key in its `~/.ssh/authorized_keys`.

**Check:** `ssh obi2@localhost 'id -un; pwd'` prints `obi2` and its home folder.

## 2. The checkout

```bash
git clone <repository-url> ~/src/obi && cd ~/src/obi && uv sync
mkdir -p ~/.local/bin ~/.local/state/obi && ln -s ~/src/obi/.venv/bin/obi ~/.local/bin/obi
echo 'export PATH="$HOME/.local/bin:$PATH:/opt/homebrew/bin"' >> ~/.zshenv
```

For voice in the web workspace, use `uv sync --extra voice` here and at every update (a plain `uv sync` removes it), then run `obi voice talk` once to download the speech model. Without it, chat takes typed questions only.

Use a checkout of its own, not the first instance's: each can then be updated separately, and neither account reads the other's home.

**Check:** `obi --help` in a new shell.

## 3. Config

Create `~/.config/obi/config.toml` and `chmod 600` it. Start from the [quick start](../../README.md#quick-start), then add:

```toml
[web]
port = 8444                      # the first instance has 8443
password = "at least 8 characters"

[service]
headless = true
instance = "second"
collectors = ["dash", "configs", "web-export", "web-snapshot"]   # the ones in step 4
```

The web server also needs a `[uisp]` section: the map's coordinates come from the controller, and without them the server exits.

**Check:** `obi routeros discover`, then `obi status`, then `obi web export`.

## 4. Scheduled collectors

Cron runs an account's jobs whether or not it is logged in. Add the ones you need with `crontab -e`, and pick minutes the first instance does not use:

```cron
* * * * *    $HOME/src/obi/.venv/bin/obi dash run       >> $HOME/.local/state/obi/dash.log 2>&1
1-59/5 * * * * $HOME/src/obi/.venv/bin/obi web snapshot >> $HOME/.local/state/obi/web-snapshot.log 2>&1
4-59/5 * * * * $HOME/src/obi/.venv/bin/obi web export   >> $HOME/.local/state/obi/web-export.log 2>&1
40 * * * *   $HOME/src/obi/.venv/bin/obi configs ingest >> $HOME/.local/state/obi/configs.log 2>&1
20 4 * * *   $HOME/src/obi/.venv/bin/obi store compact  >> $HOME/.local/state/obi/store.log 2>&1
```

Keep these log names: obi reads their age to tell whether a collector still runs. The other collectors are in the [guides](../guide/), each with its cron line.

**Check:** after two minutes, `obi dash show`.

## 5. Services

```bash
obi web start
```

This prints a few `sudo` commands. Run them as an **administrator**; they install the web server so it starts at boot. Read the definition first if you like: `plutil -p` on the file named in the first command.

**Check:** `obi web start` again now says *running*, `obi web status` says *healthy*, and `https://<this-mac>:8444` opens from another device. The first instance's `obi web status` is unchanged. Repeat for any other service you use, such as `obi incidents start`. See [services](../guide/services.md#headless-services-that-run-with-nobody-logged-in).

## 6. MCP server

`obi mcp install` registers a server named `obi` for the account it runs in. To use both instances from the account where you run Claude, add the second one there under another name:

```bash
claude mcp add --scope user obi-second -- ssh -T obi2@localhost /Users/obi2/src/obi/.venv/bin/obi mcp serve
```

This needs SSH login by key.

To share an instance's read-only tools with other people instead, see [MCP over HTTPS](../guide/chat.md#for-other-people-over-https).

**Check:** `claude mcp list` shows both, connected.

## 7. A tunnel that starts at boot

Needed only when the Mac is not on that network's LAN. The WireGuard app needs a login session, so use the command-line tools instead (**administrator**, all of this step):

```bash
brew install wireguard-tools
sudo mkdir -p -m 700 /etc/wireguard
sudo install -o root -g wheel -m 600 second.conf /etc/wireguard/second.conf
```

In `second.conf`, set `AllowedIPs` to that network's ranges only, never `0.0.0.0/0`, and leave out `DNS`. Ranges that overlap the first instance's tunnel or the Mac's own LAN send traffic the wrong way: compare with `netstat -rn -f inet` first.

Save as `/Library/LaunchDaemons/net.wireguard.second.plist`, owned by `root:wheel`, mode 644. On an Intel Mac, replace `/opt/homebrew` with `/usr/local`.

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>net.wireguard.second</string>
  <key>ProgramArguments</key>
  <array>
    <string>/opt/homebrew/bin/bash</string>
    <string>/opt/homebrew/bin/wg-quick</string>
    <string>up</string>
    <string>/etc/wireguard/second.conf</string>
  </array>
  <key>EnvironmentVariables</key>
  <dict><key>PATH</key><string>/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin</string></dict>
  <key>RunAtLoad</key><true/>
  <!-- wg-quick sets the tunnel up and exits; its helpers must outlive it -->
  <key>AbandonProcessGroup</key><true/>
  <!-- the network may not be ready yet at boot: try again until it works -->
  <key>KeepAlive</key><dict><key>SuccessfulExit</key><false/></dict>
  <key>ThrottleInterval</key><integer>30</integer>
  <key>StandardErrorPath</key><string>/var/log/wireguard-second.log</string>
</dict>
</plist>
```

```bash
sudo launchctl bootstrap system /Library/LaunchDaemons/net.wireguard.second.plist
```

This job runs Homebrew's programs as root, so whoever can write to `/opt/homebrew` can become root.

**Check:** `sudo wg show` lists a recent handshake, a device on the network answers `ping`, and the first instance's devices still answer too.

## 8. Restart the Mac

Restart it, and log in to the first account only, or to none. The second instance's web page should answer within two minutes, and `obi dash show` should be fresh.

With FileVault on, a restarted Mac waits at the unlock screen and nothing runs until someone types a password. For a planned restart, `sudo fdesetup authrestart` skips that once; after a power cut there is no way round it.

## Updating

```bash
cd ~/src/obi && git pull --ff-only && uv sync
obi web restart
```

## Removing

1. As `obi2`: `crontab -r`, and `obi web stop` (likewise for each other service) for the commands that remove it.
2. **Administrator:** run those commands. For the tunnel, `sudo wg-quick down /etc/wireguard/second.conf`, `sudo launchctl bootout system/net.wireguard.second`, then delete its plist and `/etc/wireguard/second.conf`.
3. In the account where you added it: `claude mcp remove --scope user obi-second`.
4. **Administrator:** `sudo sysadminctl -deleteUser obi2` deletes the account **and all collected data**. Copy `~/.local/state/obi` elsewhere first if you want to keep it.
