import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import bootdiff


def snap(entries):
    return bootdiff.make_snapshot(entries)


class TestLinuxParsers(unittest.TestCase):
    def test_systemctl_keeps_only_enabled(self):
        text = (
            "ssh.service enabled enabled\n"
            "cron.service enabled-runtime enabled\n"
            "bluetooth.service disabled enabled\n"
            "proc-sys-fs-binfmt_misc.automount static -\n"
            "garbage\n"
        )
        self.assertEqual(
            bootdiff.parse_systemctl_unit_files(text),
            [("ssh.service", "enabled"), ("cron.service", "enabled-runtime")],
        )

    def test_systemd_fallback_scans_wants_dirs(self):
        with tempfile.TemporaryDirectory() as tmp:
            wants = Path(tmp) / "multi-user.target.wants"
            wants.mkdir()
            (wants / "ssh.service").symlink_to("/lib/systemd/system/ssh.service")
            (wants / "cron.service").symlink_to("/lib/systemd/system/cron.service")
            entries = bootdiff.systemd_entries(
                runner=lambda cmd: None, wants_dirs=[Path(tmp)])
        self.assertEqual([e["name"] for e in entries],
                         ["cron.service", "ssh.service"])
        self.assertIn("directory scan", entries[0]["value"])

    def test_user_crontab(self):
        text = (
            "# comment\n"
            "PATH=/usr/bin\n"
            "0 3 * * * /usr/bin/backup --full\n"
            "@reboot /home/user/start.sh\n"
            "not a cron line\n"
        )
        entries = bootdiff.parse_crontab(text, "cron:user")
        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[0]["name"], "/usr/bin/backup --full")
        self.assertEqual(entries[0]["value"], "0 3 * * *")
        self.assertEqual(entries[1]["value"], "@reboot")

    def test_system_crontab_has_user_column(self):
        entries = bootdiff.parse_crontab(
            "17 * * * * root cd / && run-parts /etc/cron.hourly\n",
            "cron:/etc/crontab", system=True)
        self.assertEqual(entries[0]["name"], "cd / && run-parts /etc/cron.hourly")
        self.assertEqual(entries[0]["value"], "17 * * * * as root")

    def test_cron_and_autostart_from_temp_tree(self):
        with tempfile.TemporaryDirectory() as tmp:
            etc = Path(tmp) / "etc"
            (etc / "cron.d").mkdir(parents=True)
            (etc / "crontab").write_text("0 0 * * * root /usr/bin/rotate\n")
            (etc / "cron.d" / "backup").write_text(
                "30 2 * * 1 user /usr/bin/backup\n")
            auto = Path(tmp) / "autostart"
            auto.mkdir()
            (auto / "sync.desktop").write_text(
                "[Desktop Entry]\nName=Sync\nExec=/usr/bin/sync --daemon\n")
            (auto / "off.desktop").write_text(
                "[Desktop Entry]\nExec=/usr/bin/off\nHidden=true\n")
            entries = bootdiff.collect_linux(
                runner=lambda cmd: None, etc=etc,
                autostart_dirs=[(auto, "autostart:user")],
                wants_dirs=[Path(tmp) / "nope"])
        by_name = {(e["source"], e["name"]): e["value"] for e in entries}
        self.assertEqual(by_name[("cron:/etc/crontab", "/usr/bin/rotate")],
                         "0 0 * * * as root")
        self.assertEqual(by_name[("cron:/etc/cron.d/backup", "/usr/bin/backup")],
                         "30 2 * * 1 as user")
        self.assertEqual(by_name[("autostart:user", "sync.desktop")],
                         "/usr/bin/sync --daemon")
        self.assertIn("[disabled]", by_name[("autostart:user", "off.desktop")])


class FakeWinreg:
    """Minimal winreg stand-in: dict of (hive, subkey) -> {name: value},
    plus services under HKLM\\SYSTEM\\CurrentControlSet\\Services."""
    HKEY_CURRENT_USER = "HKCU"
    HKEY_LOCAL_MACHINE = "HKLM"

    def __init__(self, keys, services):
        self.keys = keys          # (hive, subkey) -> {value_name: value}
        self.services = services  # name -> {value_name: value}

    class _Key:
        def __init__(self, fake, hive, subkey, service=None):
            self.fake, self.hive, self.subkey, self.service = \
                fake, hive, subkey, service

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def OpenKey(self, key, subkey):
        if isinstance(key, self._Key) and key.service is None:
            if subkey not in self.services:
                raise OSError("no such service")
            return self._Key(self, key.hive, key.subkey, service=subkey)
        hive = key
        if subkey.endswith(r"CurrentControlSet\Services"):
            return self._Key(self, hive, subkey)
        if (hive, subkey) not in self.keys:
            raise OSError("no such key")
        return self._Key(self, hive, subkey)

    def EnumValue(self, key, index):
        items = sorted(self.keys[(key.hive, key.subkey)].items())
        if index >= len(items):
            raise OSError("no more values")
        name, value = items[index]
        return name, value, 1

    def EnumKey(self, key, index):
        names = sorted(self.services)
        if index >= len(names):
            raise OSError("no more keys")
        return names[index]

    def QueryValueEx(self, key, name):
        values = self.services[key.service]
        if name not in values:
            raise OSError("no such value")
        return values[name], 4


class TestWindowsParsers(unittest.TestCase):
    def fake(self):
        return FakeWinreg(
            keys={
                ("HKCU", r"Software\Microsoft\Windows\CurrentVersion\Run"):
                    {"SyncApp": r'"C:\Apps\sync.exe" --tray'},
                ("HKLM", r"Software\Microsoft\Windows\CurrentVersion\RunOnce"):
                    {"Setup": r"C:\Temp\setup.exe"},
            },
            services={
                "Spooler": {"Start": 2, "ImagePath": r"C:\Windows\spoolsv.exe"},
                "ManualSvc": {"Start": 3, "ImagePath": r"C:\Apps\manual.exe"},
                "NoStart": {"ImagePath": r"C:\Apps\x.exe"},
            },
        )

    def test_registry_run_keys(self):
        entries = bootdiff.registry_run_entries(self.fake())
        self.assertEqual(
            {(e["source"], e["name"]) for e in entries},
            {("registry:HKCU\\Run", "SyncApp"),
             ("registry:HKLM\\RunOnce", "Setup")})

    def test_only_auto_start_services(self):
        entries = bootdiff.service_entries(self.fake())
        self.assertEqual([e["name"] for e in entries], ["Spooler"])
        self.assertEqual(entries[0]["value"], r"C:\Windows\spoolsv.exe")

    def test_schtasks_csv(self):
        text = (
            '"HostName","TaskName","Status","Schedule Type","Task To Run"\r\n'
            '"PC","\\Backup","Ready","Daily","C:\\Apps\\backup.exe"\r\n'
            '"PC","\\Updater","Disabled","Weekly","C:\\Apps\\update.exe"\r\n'
        )
        entries = bootdiff.parse_schtasks_csv(text)
        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[0]["name"], "\\Backup")
        self.assertIn("Daily", entries[0]["value"])

    def test_sc_query_fallback_parse(self):
        text = (
            "SERVICE_NAME: Spooler\n"
            "        TYPE               : 110  WIN32_OWN_PROCESS\n"
            "        STATE              : 4  RUNNING\n"
            "\n"
            "SERVICE_NAME: WSearch\n"
            "        STATE              : 1  STOPPED\n"
        )
        self.assertEqual(bootdiff.parse_sc_query(text),
                         [("Spooler", "4  RUNNING"), ("WSearch", "1  STOPPED")])

    def test_collect_windows_with_fakes(self):
        with tempfile.TemporaryDirectory() as tmp:
            startup = Path(tmp)
            (startup / "sync.lnk").write_bytes(b"x" * 10)
            (startup / "desktop.ini").write_text("ignore me")
            entries = bootdiff.collect_windows(
                winreg=self.fake(),
                runner=lambda cmd: (
                    '"TaskName","Status","Schedule Type","Task To Run"\n'
                    '"\\Backup","Ready","Daily","C:\\\\backup.exe"\n'
                    if cmd[0] == "schtasks" else None),
                startup_dirs=[(startup, "startup-folder:user")])
        sources = {e["source"] for e in entries}
        self.assertIn("registry:HKCU\\Run", sources)
        self.assertIn("service", sources)
        self.assertIn("scheduled-task", sources)
        self.assertIn("startup-folder:user", sources)
        self.assertNotIn("desktop.ini", [e["name"] for e in entries])


class TestRegressions031(unittest.TestCase):
    def test_malformed_entry_types_are_value_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "bad.json"
            f.write_text(json.dumps({"entries": [
                {"source": 1, "name": "x", "value": 2}]}))
            with self.assertRaises(ValueError):
                bootdiff.load_snapshot(f)

    def test_sc_fallback_only_when_registry_unreadable(self):
        class EmptyReg:
            HKEY_CURRENT_USER = 1
            HKEY_LOCAL_MACHINE = 2
            @staticmethod
            def OpenKey(*args):
                raise OSError("no")
        def runner(cmd):
            if cmd[0] == "sc":
                return "SERVICE_NAME: Foo\n        STATE : 4  RUNNING\n"
            return None
        entries = bootdiff.collect_windows(
            winreg=EmptyReg, runner=runner, startup_dirs=[])
        self.assertEqual([e["name"] for e in entries], ["Foo"])
        self.assertIsNone(bootdiff.service_entries(EmptyReg))


class TestDiff(unittest.TestCase):
    def test_added_removed_changed(self):
        old = snap([
            bootdiff.entry("systemd", "ssh.service", "enabled"),
            bootdiff.entry("cron:user", "/usr/bin/backup", "0 3 * * *"),
            bootdiff.entry("autostart:user", "old.desktop", "/usr/bin/old"),
        ])
        new = snap([
            bootdiff.entry("systemd", "ssh.service", "enabled"),
            bootdiff.entry("cron:user", "/usr/bin/backup", "0 4 * * *"),
            bootdiff.entry("registry:HKCU\\Run", "NewApp", r"C:\new.exe"),
        ])
        diff = bootdiff.diff_snapshots(old, new)
        self.assertEqual([e["name"] for e in diff["added"]], ["NewApp"])
        self.assertEqual([e["name"] for e in diff["removed"]], ["old.desktop"])
        self.assertEqual(len(diff["changed"]), 1)
        self.assertEqual(diff["changed"][0]["old_value"], "0 3 * * *")
        self.assertEqual(diff["changed"][0]["new_value"], "0 4 * * *")
        text = bootdiff.format_diff(diff, old, new)
        self.assertIn("1 added, 1 removed, 1 changed", text)

    def test_no_diff(self):
        s = snap([bootdiff.entry("systemd", "ssh.service", "enabled")])
        diff = bootdiff.diff_snapshots(s, s)
        self.assertEqual(diff, {"added": [], "removed": [], "changed": []})
        self.assertIn("No differences", bootdiff.format_diff(diff))

    def test_duplicate_names_get_suffixed(self):
        s = snap([
            bootdiff.entry("cron:user", "/usr/bin/x", "0 1 * * *"),
            bootdiff.entry("cron:user", "/usr/bin/x", "0 2 * * *"),
        ])
        self.assertEqual([e["name"] for e in s["entries"]],
                         ["/usr/bin/x", "/usr/bin/x #2"])

    def test_renumbered_duplicates_are_not_a_change(self):
        # Same three duplicates, collected in a different order, so
        # the #2/#3 suffixes land on different values. Nothing
        # really changed.
        old = snap([
            bootdiff.entry("cron:user", "/usr/bin/x", "0 1 * * *"),
            bootdiff.entry("cron:user", "/usr/bin/x", "0 2 * * *"),
            bootdiff.entry("cron:user", "/usr/bin/x", "0 3 * * *"),
        ])
        new = snap([
            bootdiff.entry("cron:user", "/usr/bin/x", "0 3 * * *"),
            bootdiff.entry("cron:user", "/usr/bin/x", "0 1 * * *"),
            bootdiff.entry("cron:user", "/usr/bin/x", "0 2 * * *"),
        ])
        self.assertEqual(bootdiff.diff_snapshots(old, new),
                         {"added": [], "removed": [], "changed": []})

    def test_removing_one_duplicate_only_reports_that_one(self):
        # The first duplicate goes away and the rest are renumbered;
        # only the removed value may show up, no false changes.
        old = snap([
            bootdiff.entry("cron:user", "/usr/bin/x", "0 1 * * *"),
            bootdiff.entry("cron:user", "/usr/bin/x", "0 2 * * *"),
            bootdiff.entry("cron:user", "/usr/bin/x", "0 3 * * *"),
        ])
        new = snap([
            bootdiff.entry("cron:user", "/usr/bin/x", "0 2 * * *"),
            bootdiff.entry("cron:user", "/usr/bin/x", "0 3 * * *"),
        ])
        diff = bootdiff.diff_snapshots(old, new)
        self.assertEqual(diff["added"], [])
        self.assertEqual(diff["changed"], [])
        self.assertEqual(
            [(e["name"], e["value"]) for e in diff["removed"]],
            [("/usr/bin/x", "0 1 * * *")])

    def test_changed_duplicate_value_is_still_reported(self):
        old = snap([
            bootdiff.entry("cron:user", "/usr/bin/x", "0 1 * * *"),
            bootdiff.entry("cron:user", "/usr/bin/x", "0 2 * * *"),
        ])
        new = snap([
            bootdiff.entry("cron:user", "/usr/bin/x", "0 2 * * *"),
            bootdiff.entry("cron:user", "/usr/bin/x", "0 5 * * *"),
        ])
        diff = bootdiff.diff_snapshots(old, new)
        self.assertEqual(diff["added"], [])
        self.assertEqual(diff["removed"], [])
        self.assertEqual(len(diff["changed"]), 1)
        self.assertEqual(diff["changed"][0]["name"], "/usr/bin/x")
        self.assertEqual(diff["changed"][0]["old_value"], "0 1 * * *")
        self.assertEqual(diff["changed"][0]["new_value"], "0 5 * * *")

    def test_lone_name_ending_in_hash_number_keeps_its_name(self):
        # No plain "/usr/bin/x" next to it, so " #2" is part of the
        # real name, not a duplicate suffix.
        old = snap([bootdiff.entry("cron:user", "/usr/bin/x #2", "0 1 * * *")])
        new = snap([bootdiff.entry("cron:user", "/usr/bin/x #2", "0 2 * * *")])
        diff = bootdiff.diff_snapshots(old, new)
        self.assertEqual(len(diff["changed"]), 1)
        self.assertEqual(diff["changed"][0]["name"], "/usr/bin/x #2")

    def test_identical_duplicate_values_count(self):
        # Two copies of the same value down to one is a removal.
        old = snap([
            bootdiff.entry("cron:user", "/usr/bin/x", "0 1 * * *"),
            bootdiff.entry("cron:user", "/usr/bin/x", "0 1 * * *"),
        ])
        new = snap([
            bootdiff.entry("cron:user", "/usr/bin/x", "0 1 * * *"),
        ])
        diff = bootdiff.diff_snapshots(old, new)
        self.assertEqual(diff["added"], [])
        self.assertEqual(diff["changed"], [])
        self.assertEqual([e["value"] for e in diff["removed"]],
                         ["0 1 * * *"])


class TestDiffOnly(unittest.TestCase):
    def full_diff(self):
        old = snap([
            bootdiff.entry("cron:user", "/usr/bin/backup", "0 3 * * *"),
            bootdiff.entry("autostart:user", "old.desktop", "/usr/bin/old"),
        ])
        new = snap([
            bootdiff.entry("cron:user", "/usr/bin/backup", "0 4 * * *"),
            bootdiff.entry("autostart:user", "new.desktop", "/usr/bin/new"),
        ])
        return bootdiff.diff_snapshots(old, new)

    def test_parse_only_defaults_to_all(self):
        self.assertEqual(bootdiff.parse_only(None),
                         ("added", "removed", "changed"))

    def test_parse_only_normalises(self):
        # Case/whitespace ignored, repeats dropped, canonical order.
        self.assertEqual(bootdiff.parse_only(" Changed, added ,ADDED "),
                         ("added", "changed"))
        self.assertEqual(bootdiff.parse_only("removed"), ("removed",))

    def test_parse_only_rejects_bad_values(self):
        for spec in ("", ",", "added,,removed", "bogus", "added,bogus",
                     "add", "added removed"):
            with self.assertRaises(ValueError, msg=spec):
                bootdiff.parse_only(spec)

    def test_filter_diff_keeps_shape(self):
        filtered = bootdiff.filter_diff(self.full_diff(), ("added",))
        self.assertEqual([e["name"] for e in filtered["added"]],
                         ["new.desktop"])
        self.assertEqual(filtered["removed"], [])
        self.assertEqual(filtered["changed"], [])

    def test_format_diff_only_selected(self):
        diff = bootdiff.filter_diff(self.full_diff(), ("added",))
        text = bootdiff.format_diff(diff, only=("added",))
        self.assertIn("Added (1):", text)
        self.assertNotIn("Removed", text)
        self.assertNotIn("Changed", text)
        self.assertIn("Summary: 1 added", text)

    def test_format_diff_empty_selection_is_not_no_differences(self):
        diff = {"added": [], "removed": [], "changed": []}
        self.assertEqual(
            bootdiff.format_diff(diff, only=("added", "changed")),
            "No added or changed entries.")


class TestCli(unittest.TestCase):
    def run_cli(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = bootdiff.main(argv)
        return code, out.getvalue(), err.getvalue()

    def write_snap(self, folder, name, entries):
        path = Path(folder) / name
        path.write_text(json.dumps(snap(entries)))
        return str(path)

    def test_diff_exit_codes_and_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            a = self.write_snap(tmp, "a.json",
                                [bootdiff.entry("systemd", "a.service", "enabled")])
            b = self.write_snap(tmp, "b.json",
                                [bootdiff.entry("systemd", "b.service", "enabled")])
            code, out, _ = self.run_cli(["diff", a, a])
            self.assertEqual(code, 0)
            self.assertIn("No differences", out)
            code, out, _ = self.run_cli(["diff", a, b])
            self.assertEqual(code, 1)
            self.assertIn("+ [systemd] b.service", out)
            code, out, _ = self.run_cli(["diff", "--format", "json", a, b])
            self.assertEqual(code, 1)
            self.assertEqual(json.loads(out)["added"][0]["name"], "b.service")

    def write_changed_pair(self, tmp):
        a = self.write_snap(tmp, "a.json", [
            bootdiff.entry("cron:user", "/usr/bin/backup", "0 3 * * *"),
            bootdiff.entry("autostart:user", "old.desktop", "/usr/bin/old"),
        ])
        b = self.write_snap(tmp, "b.json", [
            bootdiff.entry("cron:user", "/usr/bin/backup", "0 4 * * *"),
            bootdiff.entry("autostart:user", "new.desktop", "/usr/bin/new"),
        ])
        return a, b

    def test_diff_only_filters_text_and_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            a, b = self.write_changed_pair(tmp)
            code, out, _ = self.run_cli(["diff", "--only", "added", a, b])
            self.assertEqual(code, 1)
            self.assertIn("+ [autostart:user] new.desktop", out)
            self.assertNotIn("old.desktop", out)
            self.assertNotIn("Changed", out)
            code, out, _ = self.run_cli(
                ["diff", "--only", "added,removed", "--format", "json", a, b])
            self.assertEqual(code, 1)
            data = json.loads(out)
            self.assertEqual([e["name"] for e in data["added"]],
                             ["new.desktop"])
            self.assertEqual([e["name"] for e in data["removed"]],
                             ["old.desktop"])
            self.assertEqual(data["changed"], [])

    def test_diff_only_exit_code_reflects_selection(self):
        with tempfile.TemporaryDirectory() as tmp:
            a, b = self.write_changed_pair(tmp)
            # Added/removed exist, but only "changed" is selected and
            # there is a changed entry: exit 1.
            code, out, _ = self.run_cli(["diff", "--only", "changed", a, b])
            self.assertEqual(code, 1)
            self.assertIn("Changed (1):", out)
            # Reverse direction still has all three kinds; use a pair
            # with no change in the selected category instead.
            c = self.write_snap(tmp, "c.json", [
                bootdiff.entry("cron:user", "/usr/bin/backup", "0 3 * * *"),
            ])
            code, out, _ = self.run_cli(["diff", "--only", "added", a, c])
            self.assertEqual(code, 0)
            self.assertIn("No added entries.", out)
            code, out, _ = self.run_cli(
                ["diff", "--only", "added", "--format", "json", a, c])
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out),
                             {"added": [], "removed": [], "changed": []})

    def test_diff_only_invalid_is_exit_2(self):
        with tempfile.TemporaryDirectory() as tmp:
            a, b = self.write_changed_pair(tmp)
            for spec in ("bogus", "", "added,,removed"):
                code, out, err = self.run_cli(
                    ["diff", "--only", spec, a, b])
                self.assertEqual(code, 2, spec)
                self.assertEqual(out, "")
                self.assertIn("--only expects", err)

    def test_show_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            a = self.write_snap(tmp, "a.json",
                                [bootdiff.entry("systemd", "ssh.service", "enabled")])
            code, out, _ = self.run_cli(["show", a])
            self.assertEqual(code, 0)
            self.assertIn("[systemd]", out)
            self.assertIn("ssh.service", out)

    def test_bad_snapshot_is_exit_2(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad.json"
            bad.write_text('{"nope": true}')
            code, _, err = self.run_cli(["show", str(bad)])
            self.assertEqual(code, 2)
            self.assertIn("not a bootdiff snapshot", err)
            code, _, _ = self.run_cli(["diff", str(bad), str(Path(tmp) / "missing.json")])
            self.assertEqual(code, 2)

    def test_snapshot_roundtrip(self):
        # Live snapshot of this machine, written and read back.
        with tempfile.TemporaryDirectory() as tmp:
            out_path = str(Path(tmp) / "live.json")
            code, _, _ = self.run_cli(["snapshot", "-o", out_path])
            self.assertEqual(code, 0)
            loaded = bootdiff.load_snapshot(out_path)
            self.assertEqual(loaded["tool"], "bootdiff")
            self.assertIsInstance(loaded["entries"], list)


class TestQuietDiff(unittest.TestCase):
    def test_quiet_is_one_summary_line(self):
        old = snap([bootdiff.entry("cron:user", "/usr/bin/a", "0 3 * * *"),
                    bootdiff.entry("cron:user", "/usr/bin/b", "0 4 * * *")])
        new = snap([bootdiff.entry("cron:user", "/usr/bin/a", "0 5 * * *"),
                    bootdiff.entry("cron:user", "/usr/bin/c", "@reboot")])
        diff = bootdiff.diff_snapshots(old, new)
        self.assertEqual(
            bootdiff.format_diff(diff, old, new, quiet=True),
            "Summary: 1 added, 1 removed, 1 changed")
        self.assertEqual(
            bootdiff.format_diff(diff, only=("added",), quiet=True),
            "Summary: 1 added")
        same = bootdiff.diff_snapshots(old, old)
        self.assertEqual(bootdiff.format_diff(same, quiet=True),
                         "Summary: 0 added, 0 removed, 0 changed")

    def test_quiet_cli_keeps_exit_code(self):
        with tempfile.TemporaryDirectory() as tmp:
            a, b = Path(tmp) / "a.json", Path(tmp) / "b.json"
            a.write_text(json.dumps(snap([])))
            b.write_text(json.dumps(snap(
                [bootdiff.entry("cron:user", "/usr/bin/c", "@reboot")])))
            out = io.StringIO()
            with redirect_stdout(out):
                code = bootdiff.main(["diff", "--quiet", str(a), str(b)])
            self.assertEqual(code, 1)
            self.assertEqual(out.getvalue().strip(),
                             "Summary: 1 added, 0 removed, 0 changed")
            out = io.StringIO()
            with redirect_stdout(out):
                code = bootdiff.main(["diff", "--quiet", str(a), str(a)])
            self.assertEqual(code, 0)


if __name__ == "__main__":
    unittest.main()
