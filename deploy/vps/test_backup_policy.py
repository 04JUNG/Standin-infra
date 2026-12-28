"""Verify that retention cannot delete backups before successful restore verification."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import backup


class BackupPolicyTests(unittest.TestCase):
    def setup_bundle(self, folder, snapshot="b" * 64, age_hours=0):
        bundle = Path(folder)
        (bundle / "backup.env").write_text("RESTIC_REPOSITORY=s3:https://example.invalid/test\n", encoding="utf-8")
        (bundle / "backup-verified.json").write_text(json.dumps({
            "snapshot": snapshot,
            "verified_at": (datetime.now(timezone.utc) - timedelta(hours=age_hours)).isoformat(),
        }), encoding="utf-8")
        return bundle

    def invoke(self, bundle, runner):
        with patch("sys.argv", ["backup.py", "retention", "--bundle", str(bundle)]), patch.object(backup, "run", runner):
            backup.main()

    def test_old_verification_prevents_any_deletion(self):
        with tempfile.TemporaryDirectory() as folder:
            bundle = self.setup_bundle(folder, age_hours=25)
            with patch.object(backup, "run") as runner, self.assertRaises(ValueError):
                self.invoke(bundle, runner)
            runner.assert_not_called()

    def test_unverified_newest_snapshot_prevents_deletion(self):
        with tempfile.TemporaryDirectory() as folder:
            bundle = self.setup_bundle(folder, snapshot="a" * 64)
            newest = [{"id": "b" * 64, "time": datetime.now(timezone.utc).isoformat()}]
            with patch.object(backup, "run", return_value=json.dumps(newest).encode()) as runner, self.assertRaises(ValueError):
                self.invoke(bundle, runner)
            self.assertEqual(runner.call_count, 1)
            self.assertEqual(runner.call_args.args[0][1], "snapshots")

    def test_only_older_than_seven_days_removed_after_verified_backup(self):
        now = datetime.now(timezone.utc)
        snapshots = [{"id": letter * 64, "time": (now - timedelta(days=days)).isoformat()}
                     for letter, days in (("a", 8), ("b", 0), ("c", 6))]
        calls = []
        def runner(command, **kwargs):
            calls.append(command)
            return json.dumps(snapshots).encode() if command[1] == "snapshots" else b""
        with tempfile.TemporaryDirectory() as folder:
            self.invoke(self.setup_bundle(folder), runner)
        self.assertEqual(calls[1], ["restic", "forget", "a" * 64])
        self.assertEqual(calls[2], ["restic", "prune", "--max-unused", "0"])


if __name__ == "__main__":
    unittest.main()
