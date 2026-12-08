from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

if __package__:
    from .backup_retention import list_backups, select_retained
else:
    from backup_retention import list_backups, select_retained


SCRIPT = Path(__file__).with_name("backup_retention.py")


class BackupRetentionTests(unittest.TestCase):
    def test_keeps_only_the_latest_two_backups(self) -> None:
        now = datetime(2026, 9, 24, 12, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            for age_days, hour in [
                (0, 10), (0, 9), (0, 8), (0, 7), (1, 10), (1, 9),
                (4, 10), (4, 9), (9, 10), (9, 9), (16, 10), (40, 10),
            ]:
                timestamp = now - timedelta(days=age_days, hours=12 - hour)
                name = f"radar-before-abcdef123456-{timestamp:%Y%m%dT%H%M%SZ}.db"
                path = directory / name
                path.write_bytes(b"backup")
                os.utime(path, (timestamp.timestamp(), timestamp.timestamp()))
            backups = list_backups(directory, include_legacy=False)
            retained = select_retained(backups, now)
            self.assertEqual(
                {path.name for path in retained},
                {
                    "radar-before-abcdef123456-20260924T100000Z.db",
                    "radar-before-abcdef123456-20260924T090000Z.db",
                },
            )

    def test_keeps_all_backups_when_there_are_at_most_two(self) -> None:
        now = datetime(2026, 9, 24, 12, tzinfo=timezone.utc)
        for count in range(3):
            with self.subTest(count=count), tempfile.TemporaryDirectory() as temporary:
                directory = Path(temporary)
                paths = {
                    directory / f"radar-before-abcdef123456-20260924T12000{index}Z.db"
                    for index in range(count)
                }
                for path in paths:
                    path.write_bytes(b"backup")
                backups = list_backups(directory, include_legacy=False)
                self.assertEqual(select_retained(backups, now), paths)

    def test_mixed_automatic_backups_rotate_by_mtime(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            names = [
                "radar-before-abcdef123456-20260924T120004Z.db.zst",
                "radar-before-abcdef123456-20260924T120003Z.db",
                "radar-before-abcdef123456-20260924T120002Z.db.zst",
                "radar-before-abcdef123456-20260924T120001Z.db",
            ]
            for index, name in enumerate(names):
                path = directory / name
                path.write_bytes(b"backup")
                os.utime(path, (index + 1, index + 1))

            backups = list_backups(directory, include_legacy=False)
            self.assertEqual([backup.path.name for backup in backups], list(reversed(names)))

            command = [sys.executable, str(SCRIPT), "--backup-dir", str(directory), "--apply"]
            applied = subprocess.run(command, capture_output=True, text=True, check=True)
            self.assertIn("Deleted 2 of 4 eligible backups", applied.stdout)
            self.assertEqual({path.name for path in directory.iterdir()}, set(names[-2:]))

    def test_keep_override_and_invalid_keep(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            paths = [
                directory / f"radar-before-abcdef123456-20260924T12000{index}Z.db"
                for index in range(4)
            ]
            for index, path in enumerate(paths):
                path.write_bytes(b"backup")
                os.utime(path, (index + 1, index + 1))

            command = [sys.executable, str(SCRIPT), "--backup-dir", str(directory), "--apply"]
            invalid = subprocess.run([*command, "--keep", "0"], capture_output=True, text=True)
            self.assertEqual(invalid.returncode, 2)
            self.assertIn("--keep must be at least 1", invalid.stderr)
            self.assertEqual(set(directory.iterdir()), set(paths))

            applied = subprocess.run([*command, "--keep", "3"], capture_output=True, text=True, check=True)
            self.assertIn("Deleted 1 of 4 eligible backups", applied.stdout)
            self.assertEqual(set(directory.iterdir()), set(paths[1:]))

    def test_preview_and_apply_touch_only_eligible_backups(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            for index in range(5):
                (directory / f"radar-before-abcdef123456-20260924T12000{index}Z.db").write_bytes(
                    f"backup{index}".encode()
                )
            manual = directory / "radar-pre-change.db"
            manual.write_bytes(b"manual")
            sidecars = [
                directory / f"radar-before-abcdef123456-20260924T120000Z.db{suffix}"
                for suffix in ("-wal", "-shm", ".zst-wal", ".zst.tmp")
            ]
            for sidecar in sidecars:
                sidecar.write_bytes(b"sidecar")
            outside = directory.parent / "outside-backup.db"
            symlink = directory / "radar-before-abcdef123456-20260924T120005Z.db.zst"
            try:
                symlink.symlink_to(outside)
            except OSError:
                symlink = None

            command = [sys.executable, str(SCRIPT), "--backup-dir", str(directory)]
            preview = subprocess.run(command, capture_output=True, text=True, check=True)
            self.assertIn("Would delete 3 of 5 eligible backups", preview.stdout)
            self.assertEqual(len(list(directory.glob("*.db"))), 6)
            applied = subprocess.run([*command, "--apply"], capture_output=True, text=True)
            self.assertEqual(applied.returncode, 0, applied.stderr)
            self.assertIn("Deleted 3 of 5 eligible backups", applied.stdout)
            self.assertTrue(manual.exists())
            for sidecar in sidecars:
                self.assertEqual(sidecar.read_bytes(), b"sidecar")
            if symlink is not None:
                self.assertTrue(symlink.is_symlink())

    def test_legacy_snapshots_are_only_eligible_when_requested(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            for index in range(5):
                extension = ".db.zst" if index == 4 else ".db"
                path = directory / f"radar-manual-{index}{extension}"
                path.write_bytes(f"backup{index}".encode())
                os.utime(path, (index + 1, index + 1))
            command = [sys.executable, str(SCRIPT), "--backup-dir", str(directory)]
            automatic = subprocess.run(command, capture_output=True, text=True, check=True)
            self.assertIn("Would delete 0 of 0 eligible backups", automatic.stdout)
            legacy = subprocess.run([*command, "--include-legacy"], capture_output=True, text=True, check=True)
            self.assertIn("Would delete 3 of 5 eligible backups", legacy.stdout)
            protected = subprocess.run(
                [*command, "--include-legacy", "--protect", "radar-manual-0.db"],
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertIn("Would delete 2 of 5 eligible backups", protected.stdout)
            changed = subprocess.run(
                [*command, "--include-legacy", "--apply", "--expect-delete-count", "2"],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(changed.returncode, 0)
            self.assertEqual(len(list(directory.glob("radar-manual-*.db*"))), 5)

    def test_squeeze_route_retention_does_not_touch_radar_backups(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            for index in range(5):
                extension = ".db.zst" if index % 2 == 0 else ".db"
                route = directory / f"squeeze-route-before-abcdef123456-20260924T12000{index}Z{extension}"
                route.write_bytes(f"route{index}".encode())
                os.utime(route, (index + 1, index + 1))
                (directory / f"radar-before-abcdef123456-20260924T12000{index}Z.db").write_bytes(
                    f"radar{index}".encode()
                )
            command = [
                sys.executable, str(SCRIPT), "--backup-dir", str(directory),
                "--prefix", "squeeze-route", "--apply",
            ]
            applied = subprocess.run(command, capture_output=True, text=True, check=True)
            self.assertIn("Deleted 3 of 5 eligible backups", applied.stdout)
            self.assertEqual(
                {path.name for path in directory.glob("squeeze-route-before-*.db*")},
                {
                    "squeeze-route-before-abcdef123456-20260924T120003Z.db",
                    "squeeze-route-before-abcdef123456-20260924T120004Z.db.zst",
                },
            )
            self.assertEqual(len(list(directory.glob("radar-before-*.db"))), 5)


if __name__ == "__main__":
    unittest.main()
