# Network lab

`obi lab` runs a virtual copy of some of your routers on this machine, each with its own backed-up
config, so you can try a change or reproduce a failure without touching the real ones. It uses
MikroTik's own virtual router (CHR) in QEMU.

The lab cannot reach any real network, and only this machine can reach the lab. That is not a setting.

## Before you start

- `brew install qemu`
- [Config backup](config-backup.md) running, and a discovered inventory. The backup keeps the inventory's
  RouterOS versions current, so the lab starts each router on the version it really runs.
- About 0.5 GB of memory per router. `up` refuses a lab that needs over 40% of the machine.

## Use it

```console
$ obi lab plan hub-gw relay-gw          # what it would contain; starts nothing
$ obi lab up hub-gw relay-gw            # about a minute; downloads RouterOS the first time
$ obi lab status                        # OSPF and BFD state of every link
$ obi lab cut 1 --end hub-gw            # hub's port goes down, relay's stays up
$ obi lab heal 1
$ obi lab run hub-gw '/ip/route/print'  # any RouterOS command, on the lab router only
$ obi lab down
```

`--neighbors` adds every router with a direct link to the ones you name. `--ros 7.21.5` runs all of them on
that version, `--ros hub-gw=7.21.5` just one.

| Command | Does |
|---|---|
| `obi lab cut LINK` | break a link; `--end ROUTER` for one end |
| `obi lab cut LINK --silent` | drop the traffic but leave the ports up; with `--end`, only what that router sends |
| `obi lab slow LINK --delay 20 --jitter 5 --loss 2 --rate 50` | ms, ms, percent, Mbit/s, each way |
| `obi lab power ROUTER off` / `on` | cut and restore power |
| `obi lab upgrade ROUTER VERSION` | upgrade in place and compare, [below](#rehearse-an-upgrade) |

`LINK` is a number or name from `status`.

## Rehearse an upgrade

```console
$ obi lab up hub-gw --neighbors
$ obi lab upgrade hub-gw 7.24.6
```

This installs MikroTik's package and reboots, as on the real router, so RouterOS migrates the config
itself. It then compares the lab before and after:

- what RouterOS rewrote in the config, grouped (`--lines` shows each line);
- **lost**: config entries, links, BFD sessions or routes that did not come back, on any router, and
  crashes RouterOS logged. The command exits 1 if there are any.

```
hub-gw: RouterOS 7.15.3 → 7.24.6, away 31 s (real hardware differs)
Links up: 4 → 4.  Active routes on all routers: 86 → 86.
Config rewritten by RouterOS:
  13 × /ip route add: no longer lists suppress-hw-offload=no
  1 × /ip ssh set: no longer lists always-allow-password-login=yes; now has password-authentication=yes
Nothing lost. Not covered: hardware, optics, LACP, and firmware.
```

Only links that were up before the upgrade are checked, and a route that now takes another path is not a
loss. To go back to the old version, run `down` and `up` again.

A clean result means the config survives the upgrade and the neighbours accept it. Before the real one, still
save a binary backup off the router: obi's copies have the secrets removed, so they cannot restore it.

## How it finds the links

A backup does not say what a port is cabled to. The lab pairs the addresses at the two ends of each
point-to-point link and follows each one down to a port. Switches in between are left out and the two
ends joined directly. `plan` lists the links, and says why any other is missing.

Behind a left-out switch a cut does not take the router's port down, because it would not in the field.

## Files and audit

- `~/.local/state/obi/lab/`: the running lab. `down` deletes its disks.
- `~/.cache/obi/chr/`: MikroTik's images and packages, checked against the published checksums. About 130 MB
  per version; safe to delete while no lab is running.
- Every command except `plan` and `status` is recorded in the [audit trail](audit.md).

## If something goes wrong

- **Wrong RouterOS version**: the last backup could not reach that router. Set it with `--ros ROUTER=VERSION`.
- **Lines listed as failed by `up`**: that RouterOS version, or the virtual router, refused them. The rest of
  the config is loaded.
- **A link is missing**: `obi lab plan` says why.
- **"refused its setup"**: run `up` again. A router that has just booted can refuse its first commands; the
  lab already retries.

## What it cannot tell you

- **Radios** are only links with delay and loss.
- **Hardware**: switch chip, PoE, and optics. Those config lines are left out and counted.
- **Speed**: an unlicensed CHR sends at most 1 Mbit/s per port, and except on x86 Linux it is emulated.
- **Your hardware's own RouterOS build.** The lab runs the x86 one. MikroTik's ARM virtual router loses its
  routing config in every upgrade, which real ARM routers do not.
- **LACP** to a left-out switch runs as active-backup.
- **Tunnels and internet uplinks** are not built. Secrets are not in the backups either.
- Bond ports get an MTU of 1520, so VLANs on them keep 1500 as they do on hardware.
