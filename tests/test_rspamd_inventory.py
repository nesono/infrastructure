"""Run from the repository root with python3 -m unittest discover -s tests."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from roles.compose.files.rspamd import inventory


class InventoryTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.accounts = ["first@example.test", "second@example.test"]
        for account in self.accounts:
            for folder in (".Archive", ".Junk"):
                for part in ("cur", "new", "tmp"):
                    (self.root / account / folder / part).mkdir(parents=True)
        self.archive = self.root / self.accounts[0] / ".Archive/cur"
        self.junk = self.root / self.accounts[1] / ".Junk/new"

    def test_explicit_selection_and_disjoint_labels(self):
        for i in range(12):
            (self.archive / str(i)).write_bytes(
                f"Subject: private\n\nmeeting {i}".encode()
            )
        for i in range(10):
            (self.junk / str(i)).write_bytes(
                f"Subject: private\r\n\r\noffer {i}".encode()
            )
        (self.junk / "conflict").write_bytes(b"To: other\r\n\r\nmeeting 0")
        (self.junk / "duplicate").write_bytes(b"To: third\n\noffer 0")
        (self.archive.parent / "tmp/ignore").write_bytes(b"To: other\n\noffer 1")
        first = inventory.inventory(self.root, self.accounts[:1])
        self.assertEqual(first["candidates"], {"ham": 12, "spam": 0})
        self.assertEqual(first["proposed_training_per_class"], 0)
        result = inventory.inventory(self.root, self.accounts)
        self.assertEqual(result["scanned"], 24)
        self.assertEqual(result["candidates"], {"ham": 11, "spam": 10})
        self.assertEqual(result["skipped"], {"duplicates": 1})
        self.assertEqual(result["conflicting_bodies"], 1)
        self.assertEqual(result["proposed_training_per_class"], 9)
        self.assertEqual(result["proposed_holdout_per_class"], 1)
        self.assertNotRegex(json.dumps(result), "private|meeting|offer|example.test")
        self.assertEqual(result, inventory.inventory(self.root, self.accounts[::-1]))

    def test_limits_and_unsafe_entries(self):
        (self.archive / "deleted:2,ST").write_bytes(b"To: user\n\nremoved")
        (self.archive / "link").symlink_to(self.root / "private")
        (self.archive / "large").write_bytes(b"x" * (inventory.MAX_BYTES + 1))
        (self.archive / "empty").touch()
        result = inventory.inventory(self.root, self.accounts)
        self.assertEqual(
            result["skipped"],
            {"deleted": 1, "non_file": 1, "oversize": 1, "empty_or_malformed": 1},
        )
        self.assertEqual(
            inventory.inventory(self.root, self.accounts, max_files=4), result
        )
        for limit in (-1, 0, 3):
            with self.assertRaises(ValueError):
                inventory.inventory(self.root, self.accounts, max_files=limit)

    def test_large_combined_inventory(self):
        # Stream synthetic fingerprints through the real SQLite index without
        # creating a hundred thousand fixture files on every CI run.
        def entries(_account, name):
            offset = 0 if name == ".Archive" else 50_000
            for number in range(offset, offset + 50_001):
                yield "cur", None, number.to_bytes(32, "big")

        def digest(_folder, entry, _skipped):
            return entry

        with (
            patch.object(inventory, "entries_for", entries),
            patch.object(inventory, "read_message", digest),
            patch.object(inventory, "fingerprint", lambda raw, _: raw),
        ):
            result = inventory.inventory(self.root, self.accounts)
        self.assertEqual(result["scanned"], 200_004)
        self.assertEqual(result["skipped"], {"duplicates": 100_002})
        self.assertEqual(result["conflicting_bodies"], 1)
        self.assertEqual(result["candidates"], {"ham": 50_000, "spam": 50_000})
        self.assertEqual(result["proposed_training_per_class"], 45_000)
        self.assertEqual(result["proposed_holdout_per_class"], 5_000)

    def test_selection_fails_closed(self):
        for invalid in ([], ["../outside@example.test"], self.accounts * 2):
            with self.assertRaises(ValueError):
                inventory.inventory(self.root, invalid)
        (self.root / "alias@example.test").symlink_to(self.root / self.accounts[0])
        for address in ("alias@example.test", "missing@example.test"):
            with self.assertRaises(OSError):
                inventory.inventory(self.root, [address])
