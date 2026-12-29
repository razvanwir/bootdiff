#!/usr/bin/env python3
"""
bootdiff - autostart / persistence diff

Takes a JSON snapshot of everything that starts automatically on a
machine (systemd units, cron jobs, XDG autostart entries on Linux;
Run/RunOnce registry keys, auto-start services, scheduled tasks and
Startup folders on Windows) and diffs two snapshots, so you can see
exactly what was added, removed or changed since the last snapshot.

Standard library only. Run `bootdiff --help` to get started.
"""

import argparse
import csv
import io
import json
import os
import platform
import re
import socket
import subprocess
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

__version__ = "0.4.0"

# Plain ASCII on purpose: renders the same in every terminal.
BANNER = r"""  __                __      ___  ____
 / /_  ___  ___  __/ /____ / (_) _/ _/
 / _ \/ _ \/ _ \/ __/ _  / / _/ _/
 /_.__/\___/\___/\__/\_,_/_/_//_/"""

SNAPSHOT_FORMAT = 1


def entry(source, name, value):
    return {"source": source, "name": str(name), "value": str(value)}


def _dedupe(entries):
    """Make (source, name) unique by suffixing repeats with #2, #3..."""
    seen = {}
    out = []
    for e in entries:
        key = (e["source"], e["name"])
        seen[key] = seen.get(key, 0) + 1
        if seen[key] > 1:
            e = dict(e, name=f"{e['name']} #{seen[key]}")
        out.append(e)
    return sorted(out, key=lambda e: (e["source"], e["name"]))


def _run(cmd, timeout=10):
    """Run a command, return stdout text or None if it cannot run."""
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout, check=False
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout


# ---------------------------------------------------------------- Linux

def parse_systemctl_unit_files(text):
    """Parse `systemctl list-unit-files --no-legend` output.

    Keeps units whose state starts with "enabled" (enabled,
    enabled-runtime). Returns [(unit, state), ...].
    """
    units = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1].startswith("enabled"):
            units.append((parts[0], parts[1]))
    return units


def systemd_entries(runner=_run, wants_dirs=None):
    """Enabled systemd units, system and (best effort) user scope."""
    entries = []
    got = {"systemd": False, "systemd-user": False}
    for source, cmd in (
        ("systemd", ["systemctl", "list-unit-files", "--no-pager", "--no-legend"]),
        ("systemd-user",
         ["systemctl", "--user", "list-unit-files", "--no-pager", "--no-legend"]),
    ):
        text = runner(cmd)
        if text is None:
            continue
        got[source] = True
        for unit, state in parse_systemctl_unit_files(text):
            entries.append(entry(source, unit, state))
    if not all(got.values()):
        # systemctl missing for a scope (container, chroot, no user
        # session): an enabled unit shows up as a symlink inside a
        # *.wants folder. Scan only the scope(s) systemctl missed,
        # labelled with that scope, not as system units.
        if wants_dirs is None:
            wants_dirs = [
                ("systemd", Path("/etc/systemd/system")),
                ("systemd-user", Path.home() / ".config" / "systemd" / "user"),
            ]
        elif wants_dirs and isinstance(wants_dirs[0], (str, Path)):
            # Plain path list (tests): treat as the system scope.
            wants_dirs = [("systemd", Path(d)) for d in wants_dirs]
        for source, base in wants_dirs:
            if got.get(source) or not base.is_dir():
                continue
            for wants in sorted(base.glob("*.wants")):
                if not wants.is_dir():
                    continue
                for link in sorted(wants.iterdir()):
                    entries.append(entry(
                        source, link.name,
                        f"enabled via {wants.name} (directory scan)",
                    ))
    return entries


_CRON_SPECIALS = {"@reboot", "@yearly", "@annually", "@monthly",
                  "@weekly", "@daily", "@midnight", "@hourly"}


def parse_crontab(text, source, system=False):
    """Parse crontab text into entries.

    The command is the entry name and the schedule is the value, so a
    schedule change shows up as "changed", not as add+remove.
    System crontabs (/etc/crontab, /etc/cron.d/*) have a user column.
    """
    entries = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "=" in line.split()[0] and not line.startswith("@"):
            continue  # environment assignment, e.g. PATH=...
        parts = line.split()
        if parts[0] in _CRON_SPECIALS:
            schedule, rest = parts[0], parts[1:]
        elif len(parts) >= 6:
            schedule, rest = " ".join(parts[:5]), parts[5:]
        else:
            continue
        user = ""
        if system and rest:
            user, rest = rest[0], rest[1:]
        if not rest:
            continue
        command = " ".join(rest)
        value = schedule + (f" as {user}" if user else "")
        entries.append(entry(source, command, value))
    return entries


def cron_entries(etc=Path("/etc"), runner=_run):
    entries = []
    crontab = etc / "crontab"
    if crontab.is_file():
        try:
            entries += parse_crontab(
                crontab.read_text(errors="replace"), "cron:/etc/crontab",
                system=True)
        except OSError:
            pass
    cron_d = etc / "cron.d"
    if cron_d.is_dir():
        for f in sorted(cron_d.iterdir()):
            if not f.is_file():
                continue
            try:
                entries += parse_crontab(
                    f.read_text(errors="replace"), f"cron:/etc/cron.d/{f.name}",
                    system=True)
            except OSError:
                continue
    text = runner(["crontab", "-l"])
    if text:
        entries += parse_crontab(text, "cron:user")
    return entries


def parse_desktop_file(text):
    """Return (exec, hidden) from a .desktop file's [Desktop Entry]."""
    exec_cmd, hidden, in_entry = "", False, False
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("["):
            in_entry = line == "[Desktop Entry]"
            continue
        if not in_entry or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if key == "Exec":
            exec_cmd = value
        elif key in ("Hidden", "X-GNOME-Autostart-enabled"):
            if value.lower() == "true" and key == "Hidden":
                hidden = True
            if value.lower() == "false" and key != "Hidden":
                hidden = True
    return exec_cmd, hidden


def autostart_entries(dirs=None):
    if dirs is None:
        dirs = [
            (Path.home() / ".config" / "autostart", "autostart:user"),
            (Path("/etc/xdg/autostart"), "autostart:system"),
        ]
    entries = []
    for folder, source in dirs:
        if not folder.is_dir():
            continue
        for f in sorted(folder.glob("*.desktop")):
            try:
                exec_cmd, hidden = parse_desktop_file(
                    f.read_text(errors="replace"))
            except OSError:
                continue
            value = exec_cmd or "(no Exec)"
            if hidden:
                value += " [disabled]"
            entries.append(entry(source, f.name, value))
    return entries


def collect_linux(runner=_run, etc=Path("/etc"), autostart_dirs=None,
                  wants_dirs=None):
    entries = []
    entries += systemd_entries(runner=runner, wants_dirs=wants_dirs)
    entries += cron_entries(etc=etc, runner=runner)
    entries += autostart_entries(dirs=autostart_dirs)
    return _dedupe(entries)


# -------------------------------------------------------------- Windows
# Everything below is plain parsing + an injectable registry module, so
# it is unit-tested on Linux with fakes. Live runs happen on Windows.

_RUN_KEYS = [
    ("HKCU", r"Software\Microsoft\Windows\CurrentVersion\Run"),
    ("HKCU", r"Software\Microsoft\Windows\CurrentVersion\RunOnce"),
    ("HKLM", r"Software\Microsoft\Windows\CurrentVersion\Run"),
    ("HKLM", r"Software\Microsoft\Windows\CurrentVersion\RunOnce"),
    ("HKLM", r"Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Run"),
    ("HKLM", r"Software\WOW6432Node\Microsoft\Windows\CurrentVersion\RunOnce"),
]


def registry_run_entries(winreg):
    entries = []
    hives = {"HKCU": winreg.HKEY_CURRENT_USER, "HKLM": winreg.HKEY_LOCAL_MACHINE}
    for hive_name, subkey in _RUN_KEYS:
        try:
            with winreg.OpenKey(hives[hive_name], subkey) as key:
                i = 0
                while True:
                    try:
                        name, value, _ = winreg.EnumValue(key, i)
                    except OSError:
                        break
                    i += 1
                    leaf = subkey.rsplit("\\", 1)[-1]
                    wow = " (WOW6432Node)" if "WOW6432Node" in subkey else ""
                    entries.append(entry(
                        f"registry:{hive_name}\\{leaf}{wow}", name, value))
        except OSError:
            continue
    return entries


def service_entries(winreg):
    """Auto-start services (Start=2) from the registry.

    Returns None when the Services key itself cannot be opened, so
    the caller can tell "registry unreadable" apart from "readable,
    but no auto-start services" ([]).
    """
    entries = []
    base = r"SYSTEM\CurrentControlSet\Services"
    try:
        root = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, base)
    except OSError:
        return None
    with root:
        i = 0
        while True:
            try:
                name = winreg.EnumKey(root, i)
            except OSError:
                break
            i += 1
            try:
                with winreg.OpenKey(root, name) as svc:
                    try:
                        start, _ = winreg.QueryValueEx(svc, "Start")
                    except OSError:
                        continue
                    if start != 2:
                        continue
                    try:
                        image, _ = winreg.QueryValueEx(svc, "ImagePath")
                    except OSError:
                        image = ""
                    entries.append(entry("service", name, image))
            except OSError:
                continue
    return entries


def parse_sc_query(text):
    """Parse `sc query type= service state= all` output -> [(name, state)]."""
    services, name = [], None
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("SERVICE_NAME:"):
            name = line.split(":", 1)[1].strip()
        elif line.startswith("STATE") and name:
            state = line.split(":", 1)[1].strip()
            services.append((name, state))
            name = None
    return services


def parse_schtasks_csv(text):
    """Parse `schtasks /query /fo CSV /v` output into entries."""
    entries = []
    for row in csv.DictReader(io.StringIO(text)):
        name = (row.get("TaskName") or "").strip()
        if not name or name == "TaskName":
            continue
        run = (row.get("Task To Run") or "").strip()
        schedule = (row.get("Schedule Type") or "").strip()
        status = (row.get("Status") or "").strip()
        value = run
        if schedule:
            value += f" [{schedule}]"
        if status:
            value += f" [{status}]"
        entries.append(entry("scheduled-task", name, value))
    return entries


def startup_folder_entries(dirs=None):
    if dirs is None:
        dirs = []
        appdata = os.environ.get("APPDATA")
        program_data = os.environ.get("ProgramData")
        if appdata:
            dirs.append((Path(appdata) / "Microsoft" / "Windows" /
                         "Start Menu" / "Programs" / "Startup",
                         "startup-folder:user"))
        if program_data:
            dirs.append((Path(program_data) / "Microsoft" / "Windows" /
                         "Start Menu" / "Programs" / "Startup",
                         "startup-folder:all-users"))
    entries = []
    for folder, source in dirs:
        if not folder.is_dir():
            continue
        for f in sorted(folder.iterdir()):
            if not f.is_file() or f.name.lower() == "desktop.ini":
                continue
            try:
                size = f.stat().st_size
            except OSError:
                size = -1
            entries.append(entry(source, f.name, f"{size} bytes"))
    return entries


def collect_windows(winreg=None, runner=_run, startup_dirs=None):
    if winreg is None:
        import winreg as winreg  # only exists on Windows
    entries = []
    entries += registry_run_entries(winreg)
    services = service_entries(winreg)
    if services is None:  # registry unreadable: fall back to sc query
        text = runner(["sc", "query", "type=", "service", "state=", "all"])
        if text:
            services = [entry("service", n, s) for n, s in parse_sc_query(text)]
    entries += services
    text = runner(["schtasks", "/query", "/fo", "CSV", "/v"])
    if text:
        entries += parse_schtasks_csv(text)
    entries += startup_folder_entries(dirs=startup_dirs)
    return _dedupe(entries)


# ----------------------------------------------------------- snapshot

def make_snapshot(entries=None):
    if entries is None:
        if sys.platform.startswith("win"):
            entries = collect_windows()
        else:
            entries = collect_linux()
    return {
        "tool": "bootdiff",
        "format": SNAPSHOT_FORMAT,
        "version": __version__,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "platform": platform.platform(),
        "hostname": socket.gethostname(),
        "entries": _dedupe(entries),
    }


def load_snapshot(path):
    try:
        data = json.loads(Path(path).read_text())
    except OSError as exc:
        raise ValueError(f"cannot read {path}: {exc.strerror or exc}") from exc
    except json.JSONDecodeError as exc:
        raise ValueError(f"{path} is not valid JSON: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("entries"), list):
        raise ValueError(f"{path} is not a bootdiff snapshot (no entries list)")
    for e in data["entries"]:
        if not isinstance(e, dict) or not {"source", "name", "value"} <= e.keys():
            raise ValueError(f"{path} has a malformed entry: {e!r}")
        if not all(isinstance(e[k], str) for k in ("source", "name", "value")):
            raise ValueError(
                f"{path} has a malformed entry (source/name/value must "
                f"be strings): {e!r}")
    return data


_DUPLICATE_SUFFIX = re.compile(r" #(\d+)$")


def _group_values(entries):
    """Group entry values by (source, name), duplicates together.

    In a snapshot, repeats of a name carry a " #2", " #3" suffix
    (see _dedupe) in collect order. That number is not part of the
    entry's identity: stripping it here groups all duplicates of a
    name into one list of values. A suffixed name is only stripped
    when the plain name is also present, so a lone entry whose real
    name happens to end in " #2" keeps its name.
    """
    present = {(e["source"], e["name"]) for e in entries}
    groups = {}
    for e in entries:
        name = e["name"]
        match = _DUPLICATE_SUFFIX.search(name)
        if match and int(match.group(1)) >= 2:
            base = name[:match.start()]
            if (e["source"], base) in present:
                name = base
        groups.setdefault((e["source"], name), []).append(e["value"])
    return groups


def diff_snapshots(old, new):
    """Added/removed/changed between two snapshots.

    Entries are grouped by (source, name) with duplicate suffixes
    stripped, and each group's values are compared as a multiset:
    the values count, not which duplicate got which number. So the
    same duplicates collected in a different order, or renumbered
    after one of them was removed, do not show up as changes.
    Values present on both sides cancel out; leftover old and new
    values pair up (in sorted order) as "changed", and any unpaired
    leftovers are "removed" or "added".
    """
    old_groups = _group_values(old["entries"])
    new_groups = _group_values(new["entries"])
    added, removed, changed = [], [], []
    for source, name in sorted(old_groups.keys() | new_groups.keys()):
        key = (source, name)
        old_count = Counter(old_groups.get(key, []))
        new_count = Counter(new_groups.get(key, []))
        common = old_count & new_count
        old_values = sorted((old_count - common).elements())
        new_values = sorted((new_count - common).elements())
        paired = min(len(old_values), len(new_values))
        for old_value, new_value in zip(old_values, new_values):
            changed.append({"source": source, "name": name,
                            "old_value": old_value,
                            "new_value": new_value})
        removed += [entry(source, name, value)
                    for value in old_values[paired:]]
        added += [entry(source, name, value)
                  for value in new_values[paired:]]
    return {"added": added, "removed": removed, "changed": changed}

DIFF_CATEGORIES = ("added", "removed", "changed")


def parse_only(spec):
    """Parse a ``--only`` value into a tuple of diff categories.

    Accepts a comma-separated list such as ``"added,changed"``
    (whitespace and case are ignored, repeats are dropped). Returns
    the categories in canonical order, or all of them when *spec* is
    None. Raises ValueError for an empty or unknown category.
    """
    if spec is None:
        return DIFF_CATEGORIES
    names = [part.strip().lower() for part in spec.split(",")]
    unknown = [name for name in names if name not in DIFF_CATEGORIES]
    if unknown:
        raise ValueError(
            "--only expects a comma-separated list of "
            f"{','.join(DIFF_CATEGORIES)}; got {spec!r}")
    return tuple(name for name in DIFF_CATEGORIES if name in names)


def filter_diff(diff, only):
    """Return *diff* keeping only the categories in *only*.

    Unselected categories become empty lists, so the result keeps the
    same shape (and JSON schema) as an unfiltered diff.
    """
    return {name: list(diff[name]) if name in only else []
            for name in DIFF_CATEGORIES}


def format_show(snapshot):
    lines = [
        f"host {snapshot.get('hostname', '?')}  "
        f"platform {snapshot.get('platform', '?')}  "
        f"taken {snapshot.get('created_at', '?')}",
        f"{len(snapshot['entries'])} autostart entries",
    ]
    current = None
    for e in sorted(snapshot["entries"], key=lambda x: (x["source"], x["name"])):
        if e["source"] != current:
            current = e["source"]
            lines.append(f"\n[{current}]")
        lines.append(f"  {e['name']}  =  {e['value']}")
    return "\n".join(lines)


def format_diff(diff, old=None, new=None, only=None, quiet=False):
    if only is None:
        only = DIFF_CATEGORIES
    total = sum(len(diff[name]) for name in only)
    if quiet:
        # One line for scripts and cron mail: the summary, nothing else.
        return "Summary: " + ", ".join(
            f"{len(diff[name])} {name}" for name in only)
    if total == 0:
        if tuple(only) == DIFF_CATEGORIES:
            return "No differences. Autostart entries are identical."
        return f"No {' or '.join(only)} entries."
    lines = []
    if old is not None and new is not None:
        lines.append(
            f"{old.get('created_at', '?')}  ->  {new.get('created_at', '?')}")
    if "added" in only and diff["added"]:
        lines.append(f"\nAdded ({len(diff['added'])}):")
        lines += [f"  + [{e['source']}] {e['name']}  =  {e['value']}"
                  for e in diff["added"]]
    if "removed" in only and diff["removed"]:
        lines.append(f"\nRemoved ({len(diff['removed'])}):")
        lines += [f"  - [{e['source']}] {e['name']}  =  {e['value']}"
                  for e in diff["removed"]]
    if "changed" in only and diff["changed"]:
        lines.append(f"\nChanged ({len(diff['changed'])}):")
        for e in diff["changed"]:
            lines.append(f"  ~ [{e['source']}] {e['name']}")
            lines.append(f"      old: {e['old_value']}")
            lines.append(f"      new: {e['new_value']}")
    lines.append(
        "\nSummary: "
        + ", ".join(f"{len(diff[name])} {name}" for name in only))
    return "\n".join(lines)


# ----------------------------------------------------------------- CLI

def _banner(args):
    if not getattr(args, "no_banner", False) and sys.stdout.isatty():
        print(BANNER, file=sys.stderr)
        print(f"  autostart diff  |  v{__version__}\n", file=sys.stderr)


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="bootdiff",
        description="Snapshot what starts automatically on this machine "
                    "and diff two snapshots.")
    parser.add_argument("--version", action="version",
                        version=f"bootdiff {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_snap = sub.add_parser("snapshot", help="take a snapshot (JSON)")
    p_snap.add_argument("-o", "--output",
                        help="write to this file instead of stdout")

    p_diff = sub.add_parser("diff", help="diff two snapshot files")
    p_diff.add_argument("old")
    p_diff.add_argument("new")
    p_diff.add_argument("--format", choices=("text", "json"), default="text")
    p_diff.add_argument(
        "--only", metavar="CATEGORIES",
        help="only report these categories, comma-separated: "
             "added,removed,changed (the exit code reflects only these)")
    p_diff.add_argument("--quiet", action="store_true",
                        help="print only the one-line summary (exit code unchanged)")
    p_diff.add_argument("--no-banner", action="store_true")

    p_show = sub.add_parser(
        "show", help="show a snapshot file, or the live machine if omitted")
    p_show.add_argument("file", nargs="?")
    p_show.add_argument("--format", choices=("text", "json"), default="text")
    p_show.add_argument("--no-banner", action="store_true")

    args = parser.parse_args(argv)
    try:
        if args.command == "snapshot":
            text = json.dumps(make_snapshot(), indent=2) + "\n"
            if args.output:
                Path(args.output).write_text(text)
                count = len(json.loads(text)["entries"])
                print(f"Wrote {count} entries to {args.output}",
                      file=sys.stderr)
            else:
                sys.stdout.write(text)
            return 0
        if args.command == "show":
            snapshot = load_snapshot(args.file) if args.file else make_snapshot()
            if args.format == "json":
                print(json.dumps(snapshot, indent=2))
            else:
                _banner(args)
                print(format_show(snapshot))
            return 0
        if args.command == "diff":
            only = parse_only(args.only)
            old, new = load_snapshot(args.old), load_snapshot(args.new)
            diff = filter_diff(diff_snapshots(old, new), only)
            if args.format == "json":
                print(json.dumps(diff, indent=2))
            else:
                if not args.quiet:
                    _banner(args)
                print(format_diff(diff, old, new, only=only, quiet=args.quiet))
            has_diff = any(diff[name] for name in only)
            return 1 if has_diff else 0
    except ValueError as exc:
        print(f"bootdiff: {exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"bootdiff: {exc}", file=sys.stderr)
        return 2
    return 2


def run():
    sys.exit(main())


if __name__ == "__main__":
    run()
