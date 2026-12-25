#!/usr/bin/env python3
"""Read-only Maildir inventory for the shared Rspamd Bayesian classifier."""

import hashlib
import json
import os
import re
import stat
import sys
from collections import Counter
from contextlib import contextmanager
from pathlib import Path

MAIL_ROOT = Path("/svc/volumes/mail")
MAX_BYTES = 1024 * 1024
MAX_FILES = 100_000


@contextmanager
def directory(parent, name):
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def fingerprint(folder, entry, skipped):
    if not entry.is_file(follow_symlinks=False):
        skipped["non_file"] += 1
        return None
    if "T" in entry.name.partition(":2,")[2]:
        skipped["deleted"] += 1
        return None
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(entry.name, flags, dir_fd=folder), "rb") as message:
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
                    yield messages, entry


def inventory(root, mailboxes):
    if not mailboxes or any(
        not re.fullmatch(r"[^@/\s\x00]+@[^@/\s\x00]+", m) for m in mailboxes
    ):
        raise ValueError("Supply exact mailbox addresses, one per line.")
    if len(set(mailboxes)) != len(mailboxes):
        raise ValueError("Remove repeated mailbox selections.")

    samples = {"ham": set(), "spam": set()}
    skipped = Counter()
    scanned = 0
    with directory(None, root) as base:
        for mailbox in mailboxes:
            with directory(base, mailbox) as account:
                for label, name in (("ham", ".Archive"), ("spam", ".Junk")):
                    for messages, entry in entries_for(account, name):
                        scanned += 1
                        if scanned > MAX_FILES:
                            raise ValueError(
                                "Scan limit exceeded. Select fewer mailboxes."
                            )
                        digest = fingerprint(messages, entry, skipped)
                        if digest is None:
                            continue
                        if digest in samples[label]:
                            skipped["duplicates"] += 1
                        samples[label].add(digest)

    conflicts = samples["spam"] & samples["ham"]
    eligible = {label: len(items - conflicts) for label, items in samples.items()}
    pairs = min(eligible.values())
    holdout = (pairs + 9) // 10
    return {
        "mailboxes": len(mailboxes),
        "scanned": scanned,
        "skipped": dict(skipped),
        "conflicting_bodies": len(conflicts),
        "candidates": eligible,
        "proposed_training_per_class": pairs - holdout,
        "proposed_holdout_per_class": holdout,
    }


if __name__ == "__main__":
    try:
        selected = [line.strip() for line in sys.stdin if line.strip()]
        print(json.dumps(inventory(MAIL_ROOT, selected), indent=2))
    except OSError:
        sys.exit(
            "Cannot read a selected Maildir. Check paths, permissions and concurrent moves."
        )
    except UnicodeError:
        sys.exit("Invalid mailbox input.")
    except ValueError as error:
        sys.exit(str(error))
