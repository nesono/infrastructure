#!/usr/bin/env python3
"""Read-only Maildir inventory for the shared Rspamd Bayesian classifier."""

import argparse
import hashlib
import json
import os
import re
import sqlite3
import stat
import sys
from collections import Counter
from contextlib import closing, contextmanager
from pathlib import Path

MAIL_ROOT = Path("/svc/volumes/mail")
MAX_BYTES = 1024 * 1024


@contextmanager
def directory(parent, name):
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def read_message(folder, entry, skipped):
    if not entry.is_file(follow_symlinks=False):
        skipped["non_file"] += 1
        return None
    return read_file(folder, entry.name, skipped)


def read_file(folder, name, skipped):
    if "T" in name.partition(":2,")[2]:
        skipped["deleted"] += 1
        return None
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(name, flags, dir_fd=folder), "rb") as message:
        info = os.fstat(message.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("Maildir changed during scan. Retry later.")
        if info.st_size > MAX_BYTES:
            skipped["oversize"] += 1
            return None
        raw = message.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        skipped["oversize"] += 1
        return None
    return raw


def fingerprint(raw, skipped):
    if raw is None:
        return None
    # Ignore transport headers so deliveries to several recipients match.
    body = raw.replace(b"\r\n", b"\n").partition(b"\n\n")[2].strip()
    if not body:
        skipped["empty_or_malformed"] += 1
        return None
    return hashlib.sha256(body).digest()


def entries_for(account, name):
    with directory(account, name) as folder:
        for part in ("cur", "new"):
            with directory(folder, part) as messages, os.scandir(messages) as entries:
                for entry in entries:
                    yield part, messages, entry


def inventory(root, mailboxes, max_files=None, select=None):
    if max_files is not None and max_files < 1:
        raise ValueError("--max-files must be positive.")
    if not mailboxes or any(
        not re.fullmatch(r"[^@/\s\x00]+@[^@/\s\x00]+", m) for m in mailboxes
    ):
        raise ValueError("Supply exact mailbox addresses, one per line.")
    if len(set(mailboxes)) != len(mailboxes):
        raise ValueError("Remove repeated mailbox selections.")

    skipped = Counter()
    scanned = 0
    # An empty filename gives SQLite a private, automatically removed database.
    with closing(sqlite3.connect("")) as db, directory(None, root) as base:
        db.execute("PRAGMA cache_size = -4096")
        db.execute("""
            CREATE TABLE samples (
                digest BLOB, label TEXT, mailbox INTEGER, part TEXT, filename BLOB, PRIMARY KEY (digest, label)
            ) WITHOUT ROWID
        """)
        for index, mailbox in enumerate(mailboxes):
            with directory(base, mailbox) as account:
                for label, name in (("ham", ".Archive"), ("spam", ".Junk")):
                    for part, messages, entry in entries_for(account, name):
                        scanned += 1
                        if max_files is not None and scanned > max_files:
                            raise ValueError(
                                "Scan limit exceeded. Raise or omit --max-files."
                            )
                        digest = fingerprint(
                            read_message(messages, entry, skipped), skipped
                        )
                        if digest is None:
                            continue
                        inserted = db.execute(
                            "INSERT OR IGNORE INTO samples VALUES (?, ?, ?, ?, ?)",
                            (digest, label, index, part, os.fsencode(entry.name))
                            if select
                            else (digest, label, None, None, None),
                        )
                        if inserted.rowcount == 0:
                            skipped["duplicates"] += 1

        # Each body can have one row per label. Count it once or exclude it
        # from both classes if it occurred in both Archive and Junk.
        ham, spam, conflicts = db.execute("""
            SELECT count(CASE WHEN category = 'ham' THEN 1 END),
                   count(CASE WHEN category = 'spam' THEN 1 END),
                   count(CASE WHEN category = 'conflict' THEN 1 END)
            FROM (
                SELECT CASE WHEN count(*) = 2 THEN 'conflict' ELSE min(label) END AS category
                FROM samples GROUP BY digest
            )
        """).fetchone()
        if select:
            select(db)
    eligible = {"ham": ham, "spam": spam}
    pairs = min(eligible.values())
    holdout = (pairs + 9) // 10
    return {
        "mailboxes": len(mailboxes),
        "scanned": scanned,
        "skipped": dict(skipped),
        "conflicting_bodies": conflicts,
        "candidates": eligible,
        "proposed_training_per_class": pairs - holdout,
        "proposed_holdout_per_class": holdout,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--max-files",
        type=int,
        help="abort above this many entries across all mailboxes (default: unlimited)",
    )
    args = parser.parse_args()
    try:
        selected = [line.strip() for line in sys.stdin if line.strip()]
        print(json.dumps(inventory(MAIL_ROOT, selected, args.max_files), indent=2))
    except sqlite3.Error:
        sys.exit(
            "Cannot build the temporary inventory. Check temporary storage and free space."
        )
    except OSError:
        sys.exit(
            "Cannot read a selected Maildir. Check paths, permissions and concurrent moves."
        )
    except UnicodeError:
        sys.exit("Invalid mailbox input.")
    except ValueError as error:
        sys.exit(str(error))
