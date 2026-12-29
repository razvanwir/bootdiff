# bootdiff

> What starts automatically on this machine — and what changed since last time?

bootdiff takes a JSON snapshot of autostart / persistence entries and
diffs two snapshots: added, removed, changed. Take one on a clean
machine, take another after an install, an update, or a suspicious
week, and see exactly what new thing now runs at boot or login.

Standard library only, no dependencies. Works on Linux and Windows.

## Install

```bash
pipx install git+https://github.com/razvanwir/bootdiff.git
bootdiff snapshot -o before.json
```

Or from a clone:

```bash
git clone https://github.com/razvanwir/bootdiff.git
cd bootdiff
python3 bootdiff.py snapshot -o before.json   # on Windows: py bootdiff.py ...
```

## Usage

```bash
bootdiff snapshot -o before.json   # snapshot this machine to a file
bootdiff snapshot                  # ...or print the JSON to stdout
bootdiff show                      # list autostart entries, live
bootdiff show before.json          # list entries from a snapshot
bootdiff diff before.json after.json           # what changed
bootdiff diff before.json after.json --format json
bootdiff diff --only added before.json after.json   # only new entries
bootdiff diff --quiet before.json after.json        # one summary line
```

### Example

```text
$ bootdiff diff before.json after.json
2026-12-22T10:00:00+00:00  ->  2026-12-22T18:30:00+00:00

Added (1):
  + [cron:user] /home/user/.local/bin/sync.sh  =  @reboot

Removed (1):
  - [autostart:user] old-app.desktop  =  /usr/bin/old-app

Changed (1):
  ~ [cron:user] /usr/bin/backup --full
      old: 0 3 * * *
      new: 0 4 * * *

Summary: 1 added, 1 removed, 1 changed
```

`diff --only` takes a comma-separated list of categories —
`added`, `removed`, `changed` — and reports only those (in text and
JSON alike; unselected categories are empty lists in JSON). An
unknown or empty category is an error. This is handy when you only
care about new persistence, not about entries that went away:

```bash
bootdiff diff --only added,changed before.json after.json
```

`diff --quiet` prints only the summary line
(`Summary: 1 added, 1 removed, 1 changed`) — handy in cron mail or a
login script. The exit code is unchanged.

Exit codes are script-friendly: `diff` exits `0` when nothing
changed, `1` when something did, `2` on a bad/missing snapshot file
or a bad `--only` value. With `--only`, the exit code reflects only
the selected categories, so `--only added` exits `0` when entries
were merely removed. So a cron job or a login script can alert you:

```bash
bootdiff snapshot -o /tmp/now.json
bootdiff diff ~/bootdiff-baseline.json /tmp/now.json || echo "autostart changed"
```

## What it collects

| Platform | Source | Entries |
|----------|--------|---------|
| Linux | `systemd` / `systemd-user` | Enabled units from `systemctl list-unit-files` (system + user). If `systemctl` is unavailable, falls back to scanning `*.wants` folders in `/etc/systemd/system` and `~/.config/systemd/user` |
| Linux | `cron:/etc/crontab`, `cron:/etc/cron.d/<file>`, `cron:user` | Each job: command as the name, schedule (+ user for system crontabs) as the value, so a schedule change is a "changed" entry |
| Linux | `autostart:user`, `autostart:system` | `~/.config/autostart/*.desktop` and `/etc/xdg/autostart/*.desktop`, with the `Exec` line; disabled entries (`Hidden=true`) are marked `[disabled]` |
| Windows | `registry:HKCU\Run`, `registry:HKLM\RunOnce`, ... | `Run`/`RunOnce` values under HKCU and HKLM, including the `WOW6432Node` variants |
| Windows | `service` | Auto-start services (`Start=2`) with their `ImagePath`; falls back to parsing `sc query` if the registry is unreadable |
| Windows | `scheduled-task` | Tasks from `schtasks /query /fo CSV /v`, with the program, schedule type and status |
| Windows | `startup-folder:user`, `startup-folder:all-users` | Files in the per-user and all-users Startup folders |

Anything a source cannot read (missing folder, no permission, no
`systemctl`) is skipped, never a crash — a snapshot from a container
or a locked-down account still contains everything it could see.

## Snapshot format

Plain JSON with stable ordering, easy to diff with other tools.
**Not safe to commit or share as-is:** a snapshot contains the
hostname, cron commands, autostart `Exec` lines and registry
values, which can include paths, usernames or tokens. Treat it
like a config dump from that machine (the bundled `.gitignore`
already ignores `*.json` for this reason).

```json
{
  "tool": "bootdiff",
  "format": 1,
  "version": "0.4.0",
  "created_at": "2026-12-22T10:00:00+00:00",
  "platform": "Linux-...",
  "hostname": "example-host",
  "entries": [
    {"source": "systemd", "name": "ssh.service", "value": "enabled"},
    {"source": "cron:user", "name": "/usr/bin/backup", "value": "0 3 * * *"}
  ]
}
```

An entry is identified by `(source, name)`; if the `value` differs
between snapshots it is reported as changed. When the same
`(source, name)` occurs more than once — the same cron command on
two schedules, say — the repeats get `#2`, `#3` suffixes in the
snapshot so names stay unique, but `diff` compares the duplicate
values as a group and ignores the numbering. Collecting the same
duplicates in a different order shows no difference, and removing
one duplicate reports only that value, not false changes for the
renumbered rest. A duplicate value that appears or changes is
still reported.

## Options

| Command | Flag | Description |
|---------|------|-------------|
| `snapshot` | `-o, --output FILE` | Write JSON to FILE instead of stdout |
| `diff OLD NEW` | `--format text\|json` | Report format (default `text`) |
| `diff OLD NEW` | `--only added,removed,changed` | Report only these categories (comma-separated, any subset); exit code reflects only these |
| `diff OLD NEW` | `--quiet` | Print only the one-line summary; exit code unchanged |
| `show [FILE]` | `--format text\|json` | Live machine if FILE is omitted |
| `diff`, `show` | `--no-banner` | Hide the ASCII banner (already hidden when piped) |
| any | `--version` | Print version and exit |

## Limits and known issues

- Coverage is the sources in the table above, not every persistence
  mechanism: no systemd timers/sockets beyond enabled unit files,
  no `/etc/cron.hourly`-style periodic folders, no XDG dirs beyond
  the two listed, and on Windows no Winlogon/RunOnceEx/WMI
  persistence. A clean diff means "nothing changed in what bootdiff
  collects", not "this machine is clean".
- `schtasks` CSV headers are matched in English; on a localized
  Windows the scheduled-task source may come back empty.
- The Windows paths are tested against fakes and sample output, not
  on a live Windows machine (see Development).

## Development

```bash
python3 -m unittest discover -s tests -v
```

Tests cover the Linux parsers (systemctl, crontab, .desktop files,
the `*.wants` fallback) against temp directory trees, the Windows
parsers (registry Run keys, auto-start services, `schtasks` CSV,
`sc query`) against a fake `winreg` and sample output, the diff
logic (including `--only` filtering and its validation), and the CLI
including exit codes. The Windows code paths are
tested through those fakes, not on a live Windows machine.

## License

MIT — see [LICENSE](LICENSE)
