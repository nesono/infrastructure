#!/usr/bin/env python3
"""One-time, opt-in Bayes bootstrap from selected Maildirs."""

import argparse
import fcntl
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
from collections import Counter
from contextlib import ExitStack, contextmanager
from pathlib import Path

from inventory import MAIL_ROOT, directory, fingerprint, inventory, read_file

LIVE = "/svc/volumes/docker-compose/docker-compose.yaml"
STATE = Path("/root/rspamd-seed")
LABELS = ("spam", "ham")


class SeedError(Exception):
    """An operator-facing error without message or mailbox data."""


def compose(stack, *args, raw=b""):
    return (
        subprocess.run(
            ["docker", "compose", "-f", str(stack), *args],
            env={k: v for k, v in os.environ.items() if k != "COMPOSE_PROJECT_NAME"},
            input=raw,
            capture_output=True,
            check=True,
            timeout=120,
        )
        .stdout.decode()
        .strip()
    )


def redis(stack, *args):
    return compose(
        stack, "exec", "-T", "redis_rspamd", "redis-cli", "-e", "--raw", *args
    )


def counts():
    return {
        label: int(redis(LIVE, "HGET", "RS", "learns_" + label) or 0)
        for label in LABELS
    }


def learn(stack, label, raw, service="rspamd"):
    result = json.loads(
        compose(
            stack,
            "exec",
            "-T",
            service,
            "rspamc",
            "-j",
            "-h",
            "127.0.0.1:11334",
            "learn_" + label,
            raw=raw,
        )
    )
    if result.get("success") is True:
        return True
    if (stack == LIVE or service != "rspamd") and result.get("error", "").endswith(
        f"has been already learned as {label}, ignore it"
    ):
        return False
    if (
        service == "rspamd"
        and stack != LIVE
        and "less tokens than required" in result.get("error", "")
    ):
        return False
    raise SeedError("Rspamd did not confirm learning")


@contextmanager
def probe():
    # Let the deployed tokenizer compute cache IDs without sending any mail
    # to the live controller. Only the two scratch services share this network.
    services = json.loads(compose(LIVE, "config", "--format", "json"))["services"]
    stack = {
        "services": {
            name: {"image": services[name]["image"], "logging": {"driver": "none"}}
            for name in ("redis_rspamd", "rspamd")
        },
        "networks": {"default": {"internal": True}},
        "configs": {"bayes": {"content": 'servers = "redis_rspamd:6379";'}},
    }
    stack["services"]["redis_rspamd"].update(
        command=["redis-server", "--save", ""], tmpfs=["/data"]
    )
    stack["services"]["rspamd"].update(
        configs=[
            {"source": "bayes", "target": "/etc/rspamd/local.d/classifier-bayes.conf"}
        ],
        healthcheck={
            "test": ["CMD", "rspamc", "stat"],
            "interval": "2s",
            "retries": 30,
        },
    )
    with temporary_project(stack) as path:
        yield path


@contextmanager
def temporary_project(stack):
    with tempfile.TemporaryDirectory(prefix="seed") as tmp:
        path = Path(tmp) / "compose.json"
        stack["name"] = "seed" + os.urandom(8).hex()
        path.write_text(json.dumps(stack))
        try:
            compose(path, "up", "-d", "--wait", "--wait-timeout", "80")
            yield path
        finally:
            compose(path, "down", "-v")


# Rspamd 4.3.4 normally reverses a cached opposite label. For a worker
# dedicated to one requested class, report every existing ID as a duplicate
# of that class. This read-only lookup uses the actual learning task's ID.
GUARD = """
local conf = cmsgpack.unpack(ARGV[1])
local id = string.sub(KEYS[1], 1, conf.cache_elt_len)
for i = 0, conf.cache_max_keys do
    local prefix = conf.cache_prefix .. string.rep('X', i)
    if redis.call('HEXISTS', prefix, id) == 1 then return 'CLASS_ID' end
end
return nil
"""


@contextmanager
def trainer(label):
    config = json.loads(compose(LIVE, "config", "--format", "json"))
    image = config["services"]["rspamd"]["image"]
    network = config["networks"]["rspamd_internal"]
    if image != "rspamd/rspamd:4.3.4" or not network.get("internal"):
        raise SeedError("Verify training guard compatibility with the deployed stack")
    class_id = {"spam": "1", "ham": "0"}[label]
    service = "seed_" + label
    stack = {
        "networks": {"default": {"external": True, "name": network["name"]}},
        "configs": {
            "bayes": {"content": 'servers = "redis_rspamd:6379";'},
            "controller": {"content": 'bind_socket = "127.0.0.1:11334";'},
            "guard": {"content": GUARD.replace("CLASS_ID", class_id)},
        },
        "services": {
            service: {
                "image": image,
                "logging": {"driver": "none"},
                "configs": [
                    {
                        "source": "bayes",
                        "target": "/etc/rspamd/local.d/classifier-bayes.conf",
                    },
                    {
                        "source": "controller",
                        "target": "/etc/rspamd/override.d/worker-controller.inc",
                    },
                    {
                        "source": "guard",
                        "target": "/usr/share/rspamd/lualib/redis_scripts/bayes_cache_check.lua",
                    },
                ],
                "healthcheck": {
                    "test": ["CMD", "rspamc", "stat"],
                    "interval": "2s",
                    "retries": 30,
                },
            }
        },
    }
    with temporary_project(stack) as path:
        yield lambda raw: learn(path, label, raw, service)


def cache_id(path, raw):
    if not learn(path, "spam", raw):
        return ""
    # Only the disposable Redis ever has its cache cleared.
    key = redis(
        path,
        "EVAL",
        """
        local ids = redis.call('HKEYS','learned_ids')
        if #ids == 0 then return '' end
        if #ids ~= 1 then return redis.error_reply('unexpected cache') end
        redis.call('DEL','learned_ids')
        return ids[1]
    """,
        "0",
    )
    return key


def previous(key):
    return redis(
        LIVE,
        "EVAL_RO",
        """
        local id = ARGV[1]
        for i=0,5 do
            local value = redis.call('HGET','learned_ids'..string.rep('X',i),id)
            if value == '1' then return 'spam' end
            if value == '0' then return 'ham' end
            if value then return redis.error_reply('unknown label') end
        end
        return ''
    """,
        "0",
        key,
    )


def message(db, mailboxes, label, digest):
    row = db.execute(
        "SELECT mailbox,part,filename FROM samples WHERE label=? AND digest=?",
        (label, digest),
    ).fetchone()
    if row is None:
        raise SeedError("Message missing")
    index, part, filename = row
    folder = ".Junk" if label == "spam" else ".Archive"
    with (
        directory(None, MAIL_ROOT) as root,
        directory(root, mailboxes[index]) as account,
        directory(account, folder) as source,
        directory(source, part) as fd,
    ):
        raw = read_file(fd, os.fsdecode(filename), Counter())
    if fingerprint(raw, Counter()) != digest:
        raise SeedError("Maildir changed")
    return raw


def plan(db, mailboxes):
    start = counts()
    seen = set()
    pool = {label: [] for label in LABELS}
    with probe() as path:
        for label in LABELS:
            # SHA-256 order gives a reproducible sample independent of Maildir order.
            rows = db.execute(
                """
                SELECT digest FROM samples s WHERE label=? AND NOT EXISTS
                (SELECT 1 FROM samples t WHERE t.digest=s.digest AND t.label!=s.label)
                ORDER BY digest LIMIT 250
            """,
                (label,),
            )
            for (digest,) in rows:
                raw = message(db, mailboxes, label, digest)
                key = cache_id(path, raw)
                if not key or key in seen or previous(key):
                    continue
                seen.add(key)
                pool[label].append([digest.hex(), hashlib.sha256(raw).hexdigest(), key])
                if label == "ham" and len(pool[label]) >= max(
                    len(pool["spam"]), len(pool["spam"]) + start["spam"] - start["ham"]
                ):
                    break
    reserve = (min(map(len, pool.values())) + 9) // 10
    target = min(start[k] + len(pool[k]) - reserve for k in LABELS)
    if not reserve or target <= max(start.values()) or counts() != start:
        raise SeedError("Insufficient samples or counts changed")
    return {
        "selection": hashlib.sha256(json.dumps(mailboxes).encode()).hexdigest(),
        "start": start,
        "holdout": {k: pool[k][:reserve] for k in LABELS},
        "train": {k: pool[k][reserve : reserve + target - start[k]] for k in LABELS},
    }


def save(path, data):
    temp = path.with_suffix(".tmp")
    with temp.open("w") as file:
        json.dump(data, file)
        file.flush()
        os.fsync(file.fileno())
    temp.replace(path)


def checksum(path):
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def apply(db, mailboxes, batch, acknowledge, skip):
    backup = STATE / "dump.rdb"
    journal = STATE / "progress.json"
    position = acknowledge if acknowledge is not None else skip
    if position is not None and not journal.exists():
        raise SeedError("No training journal")
    if not journal.exists():
        if backup.exists() or counts() != batch["start"]:
            raise SeedError("Check snapshot or changed baseline")
        if redis(LIVE, "SAVE") != "OK":
            raise SeedError("Snapshot failed")
        compose(LIVE, "exec", "-T", "redis_rspamd", "redis-check-rdb", "/data/dump.rdb")
        compose(LIVE, "cp", "redis_rspamd:/data/dump.rdb", str(backup))
        backup.chmod(0o600)
        save(
            journal,
            {
                "done": 0,
                "pending": False,
                "backup": checksum(backup),
            },
        )
    progress = json.loads(journal.read_text())
    if not backup.stat().st_size or checksum(backup) != progress["backup"]:
        raise SeedError("Snapshot changed")
    expected = batch["start"].copy()
    items = [(label, item) for label in LABELS for item in batch["train"][label]]
    done = progress["done"]
    if not 0 <= done <= len(items):
        raise SeedError("Invalid training position")
    duplicates = progress.setdefault("duplicates", [])
    for index, (label, _) in enumerate(items[:done], 1):
        if index not in duplicates:
            expected[label] += 1

    # A missing receipt is ambiguous. Require an explicit position and
    # independently verified outcome. Neither path submits a message.
    if position is not None:
        if (
            not progress["pending"]
            or progress.get("confirmed")
            or position != done + 1
            or done >= len(items)
        ):
            raise SeedError("Pending position changed")
        label, (_, _, key) = items[done]
        if acknowledge is not None:
            expected[label] += 1
        if previous(key) or counts() != expected:
            raise SeedError("Cannot reconcile pending write")
        if skip is not None:
            duplicates.append(position)
        else:
            progress["acknowledged"] = position
        progress.update(done=position, pending=False)
        save(journal, progress)
        action = "skipped_duplicate" if skip is not None else "acknowledged"
        print(json.dumps({action: position, "counts": expected}))
        return

    with ExitStack() as resources:
        workers = {}
        for index, (label, (body, full, key)) in enumerate(items[done:], done + 1):
            cached = previous(key)
            confirmed = progress["pending"] and progress.get("confirmed", False)
            if not confirmed and not (progress["pending"] and cached == label):
                if counts() != expected or cached:
                    raise SeedError("Concurrent learning or unresolved pending write")
                raw = message(db, mailboxes, label, bytes.fromhex(body))
                if hashlib.sha256(raw).hexdigest() != full:
                    raise SeedError("Message changed")
                if label not in workers:
                    workers[label] = resources.enter_context(trainer(label))
                if counts() != expected or previous(key):
                    raise SeedError("Concurrent learning")
                progress.update(pending=True, confirmed=False)
                save(journal, progress)
                if not workers[label](raw):
                    if counts() != expected or previous(key) not in ("", label):
                        raise SeedError("Unexpected counters or label after duplicate")
                    duplicates.append(index)
                    progress.update(done=index, pending=False)
                    save(journal, progress)
                    continue
                progress["confirmed"] = True
                save(journal, progress)
            expected[label] += 1
            if previous(key) not in ("", label) or counts() != expected:
                raise SeedError("Unexpected learning result")
            progress.update(done=index, pending=False, confirmed=False)
            save(journal, progress)
    if counts() != expected:
        raise SeedError("Counts changed")
    print(
        json.dumps(
            {
                "processed": len(items),
                "learned": len(items) - len(duplicates),
                "duplicates": len(duplicates),
                "counts": expected,
            }
        )
    )


def execute(db, mailboxes, confirm, acknowledge=None, skip=None):
    path = STATE / "plan.json"
    if not path.exists():
        if confirm or (STATE / "progress.json").exists():
            raise SeedError("Preview required")
        save(path, plan(db, mailboxes))
    batch = json.loads(path.read_text())
    if batch["selection"] != hashlib.sha256(json.dumps(mailboxes).encode()).hexdigest():
        raise SeedError("Selection changed")
    token = checksum(path)[:16]
    print(
        json.dumps(
            {
                "baseline": batch["start"],
                "train": {k: len(v) for k, v in batch["train"].items()},
                "holdout_per_class": len(batch["holdout"]["spam"]),
                "plan": token,
            }
        ),
        flush=True,
    )
    if confirm:
        if confirm != token:
            raise SeedError("Wrong plan")
        for group in ("train", "holdout"):
            for label, items in batch[group].items():
                for body, _, key in items:
                    if db.execute(
                        "SELECT label FROM samples WHERE digest=?",
                        (bytes.fromhex(body),),
                    ).fetchall() != [(label,)]:
                        raise SeedError("Selection changed")
                    if group == "holdout" and previous(key):
                        raise SeedError("Holdout changed")
        apply(db, mailboxes, batch, acknowledge, skip)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", metavar="PLAN")
    recovery = parser.add_mutually_exclusive_group()
    recovery.add_argument(
        "--skip-duplicate",
        type=int,
        metavar="POSITION",
        help="skip one pending entry confirmed as a duplicate in live logs and exit",
    )
    recovery.add_argument(
        "--acknowledge-pending",
        type=int,
        metavar="POSITION",
        help="record one independently verified pending write and exit",
    )
    args = parser.parse_args()
    if (
        args.acknowledge_pending is not None or args.skip_duplicate is not None
    ) and not args.apply:
        parser.error("recovery requires --apply PLAN")
    os.umask(0o077)
    try:
        STATE.mkdir(mode=0o700, exist_ok=True)
        with directory(None, STATE) as fd:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            selected = [line.strip() for line in sys.stdin if line.strip()]
            inventory(
                MAIL_ROOT,
                selected,
                select=lambda db: execute(
                    db,
                    selected,
                    args.apply,
                    args.acknowledge_pending,
                    args.skip_duplicate,
                ),
            )
    except SeedError as error:
        sys.exit(f"Seed stopped. {error}.")
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
        command = error.cmd[4:]
        step = command[3] if command[0] == "exec" else command[0]
        reason = (
            "timeout"
            if isinstance(error, subprocess.TimeoutExpired)
            else f"exit code {error.returncode}"
        )
        sys.exit(
            f"Seed stopped during Docker Compose {step} ({reason}). Check Redis counts before retrying."
        )
    except (OSError, ValueError, sqlite3.Error):
        sys.exit(
            "Seed stopped. Check selection, plan, snapshot, Docker and Redis counts before retrying."
        )
