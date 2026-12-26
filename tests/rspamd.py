"""Exercise the deployment's Rspamd classifiers with disposable Docker volumes."""

import http.client
import imaplib
import json
import smtplib
import subprocess
import tempfile
import time
from pathlib import Path


def run(*args, message=None):
    return subprocess.check_output(args, input=message, text=True)


source = json.loads(
    run(
        "docker",
        "compose",
        "-f",
        "roles/compose/files/docker-compose.yaml",
        "config",
        "--format",
        "json",
    )
)
services = {name: source["services"][name] for name in ("redis_rspamd", "rspamd")}
configs = {
    name: {"content": cfg["content"]}
    for name, cfg in source["configs"].items()
    if name.startswith("rspamd_")
}
# Use the production mailbox definitions and feedback plugins with disposable
# local authentication. Keep the listener on loopback and omit production SQL.
dovecot = source["services"]["dovecot"]
files = Path("roles/compose/files/dovecot").resolve()
production_config = (files / "dovecot.conf").read_text()


def dovecot_block(name):
    # Top-level blocks close at column zero, nested blocks are indented.
    start = production_config.index(f"\n{name} {{") + 1
    end = production_config.index("\n}\n", start) + 3
    return production_config[start:end]


configs["imap_test"] = {
    "content": production_config.split("protocols =", 1)[0]
    + dovecot_block("protocol lmtp")
    + dovecot_block("sieve_script personal")
    + """
protocols = imap lmtp
service lmtp {
  inet_listener lmtp {
    port = 2424
  }
}
ssl = no
auth_allow_cleartext = yes
mail_home = /srv/mail/%{user}
mail_uid = 3000
mail_gid = 8
log_path = /dev/stderr
passdb static {
  password = test
}
userdb static {
}
"""
}
services["dovecot"] = {
    "image": dovecot["image"],
    "entrypoint": ["dovecot", "-F", "-c", "/etc/dovecot/test.conf"],
    "configs": [{"source": "imap_test", "target": "/etc/dovecot/test.conf"}],
    "ports": ["127.0.0.1::143", "127.0.0.1::2424"],
    "tmpfs": ["/srv/mail:uid=3000,gid=8,mode=0700"],
    "volumes": [
        f"{files}/feedback:/etc/dovecot/feedback:ro",
        next(v for v in dovecot["volumes"] if v["source"] == "rspamd_feedback"),
    ],
}
# Force decisive scores independently of live DNS lists, only in the test stack.
configs["rspamd_verdict"]["content"] += """
for name, score in pairs({TEST_SPAM = 50, TEST_HAM = -50}) do
  rspamd_config:register_symbol({
    name = name, score = score,
    callback = function(task) return task:get_subject() == name end
  })
end
"""
stack = {
    "services": services,
    "configs": configs,
    "volumes": {
        "redis_rspamd_data": {},
        "rspamd_data": {},
        "rspamd_feedback": {
            "driver_opts": source["volumes"]["rspamd_feedback"]["driver_opts"]
        },
    },
    "networks": {"mail_external": {}, "rspamd_internal": {"internal": True}},
}


def compose(*args, **kwargs):
    return run("docker", "compose", "-f", str(path), *args, **kwargs)


def redis(*args):
    return compose("exec", "-T", "redis_rspamd", "redis-cli", "--raw", *args).strip()


def scan(subject, body, *extra):
    message = (
        f"From: sender@example.org\nTo: test@example.net\nSubject: {subject}\n\n"
        f"{body}\n"
    )
    result = compose(
        "exec",
        "-T",
        "rspamd",
        "rspamc",
        "-h",
        "localhost:11333",
        "--timeout=30",
        "--queue-id",
        subject,
        "-i",
        "192.0.2.1",
        *extra,
        message=message,
    )
    print(subject, result.splitlines()[:5])
    assert "Action: no action" in result, result
    assert f"Symbol: {subject} " in result, result


def counts():
    return redis("HMGET", "RS", "learns_spam", "learns_ham").splitlines()


def dovecot_port(port):
    return int(compose("port", "dovecot", str(port)).rsplit(":", 1)[1])


def check_controller_access():
    assert not services["rspamd"].get("ports")

    # Dovecot mounts the controller socket and already includes curl.
    def controller(user, endpoint):
        return compose(
            "exec",
            "-T",
            "--user",
            user,
            "dovecot",
            "curl",
            "-qs",
            "--max-time",
            "5",
            "--unix-socket",
            "/run/feedback/controller.sock",
            "--output",
            "/dev/null",
            "--write-out",
            "%{http_code}",
            f"http://localhost/{endpoint}",
        )

    assert controller("0:0", "") == "200"
    assert controller("0:0", "stat") == "200"
    try:
        controller("65534:65534", "stat")
    except subprocess.CalledProcessError as error:
        assert error.returncode == 7, error
    else:
        raise AssertionError("Unrelated user could reach the controller socket")


def check_automatic_filing():
    # Exercise delivery through Sieve. IMAP APPEND bypasses LMTP.
    before = counts()
    user = "filing@example.org"
    with imaplib.IMAP4("127.0.0.1", dovecot_port(143), timeout=10) as client:
        client.login(user, "test")
        assert client.create("Junk")[0] == "OK"
        compose(
            "exec",
            "-T",
            "-u",
            "3000:8",
            "dovecot",
            "sh",
            "-ec",
            'cat > "$1"',
            "sh",
            f"/srv/mail/{user}/dovecot.sieve",
            message='require "fileinto"; fileinto "Junk";\n',
        )
        with smtplib.LMTP(
            "127.0.0.1",
            dovecot_port(2424),
            timeout=10,
        ) as relay:
            assert not relay.sendmail(
                "sender@example.org",
                [user],
                f"From: sender@example.org\nTo: {user}\nSubject: Automatic filing\n\n"
                "Here are the first rehearsal schedules for next Thursday at the new "
                "local school theatre. Please remember to bring your instruments along.",
            )
        assert client.select("Junk")[1] == [b"1"]
        assert counts() == before, counts()


def check_feedback():
    message = (
        b"From: sender@example.org\r\nSubject: Rehearsal\r\n\r\n"
        b"The rehearsal runs late again and we have some more time to adjust "
        b"our favourite phrases before the concert starts tomorrow."
    )
    with imaplib.IMAP4("127.0.0.1", dovecot_port(143), timeout=10) as client:
        client.login("tester", "test")
        for folder in ("Junk", "Archive", "Projects", "Trash", "Drafts", "Sent"):
            assert client.create(folder)[0] == "OK"
        assert client.append("Junk", None, None, message)[0] == "OK"

        def move(src, dest):
            assert client.select(src)[1] == [b"1"]
            uid = client.uid("SEARCH", None, "ALL")[1][0]
            assert client.uid("MOVE", uid, dest)[0] == "OK"

        assert counts() == ["1", "1"], counts()
        move("Junk", "Trash")
        assert counts() == ["1", "1"], counts()
        move("Trash", "INBOX")
        move("INBOX", "Archive")
        assert counts() == ["1", "1"], counts()
        move("Archive", "Junk")
        for folder in ("Trash", "Drafts", "Sent"):
            move("Junk", folder)
            assert counts() == ["2", "1"], counts()
            move(folder, "Junk")
        for folder in ("Archive", "Projects", "INBOX"):
            assert counts() == ["2", "1"], counts()
            move("Junk", folder)
            assert counts() == ["1", "2"], counts()
            if folder != "INBOX":
                move(folder, "Junk")
        # A scanner outage must not prevent filing the message.
        compose("stop", "rspamd")
        move("INBOX", "Junk")
        assert client.select("Junk")[1] == [b"1"]
        assert counts() == ["1", "2"], counts()


def check_seed():
    import hashlib
    import sys
    from unittest import TestCase
    from unittest.mock import patch

    sys.path.insert(0, str(Path("roles/compose/files/rspamd").resolve()))
    import seed

    seed.LIVE = path
    seed.STATE = Path(directory) / "state"
    seed.STATE.mkdir()
    seed.MAIL_ROOT = Path(directory) / "mail"
    accounts = ["test@example.org"]
    for folder in (".Archive", ".Junk"):
        base = seed.MAIL_ROOT / accounts[0] / folder
        (base / "new").mkdir(parents=True)
        (base / "cur").mkdir()
        for i in range(5):
            words = " ".join(
                hashlib.sha256(f"{folder}{i}{j}".encode()).hexdigest()[:10]
                for j in range(35)
            )
            raw = f"From: sender@example.org\nSubject: Test\n\n{words}\n".encode()
            (base / "cur" / str(i)).write_bytes(raw)
    # Probe every Junk candidate, including one too short for Bayes.
    (base / "cur" / "short").write_bytes(
        b"From: sender@example.org\nSubject: Hello\n\nHi"
    )
    # This Junk message was explicitly corrected to ham. Never reverse it.
    seed.learn(path, "ham", raw)
    assert counts() == ["1", "3"]

    assert seed.learn(path, "ham", raw) is False
    # Deliberately bypass the preview ID check. The actual learning task
    # must reject an attempt to reverse the previous ham correction.
    with seed.trainer("spam") as submit:
        assert submit(raw) is False
    assert counts() == ["1", "3"]

    def invoke(token=None, ack=None, skip=None):
        seed.inventory(
            seed.MAIL_ROOT,
            accounts,
            select=lambda db: seed.execute(db, accounts, token, ack, skip),
        )

    invoke()
    assert counts() == ["1", "3"]
    plan = seed.STATE / "plan.json"
    batch = json.loads(plan.read_text())
    assert [len(batch["train"][label]) for label in seed.LABELS] == [3, 1]
    token = hashlib.sha256(plan.read_bytes()).hexdigest()[:16]
    rejected = TestCase().assertRaisesRegex
    with rejected(seed.SeedError, "Wrong plan"):
        invoke("wrong")
    with (
        patch.object(seed, "previous", return_value="ham"),
        rejected(seed.SeedError, "Holdout changed"),
    ):
        invoke(token)
    with (
        patch.object(seed, "counts", return_value={"spam": 2, "ham": 3}),
        rejected(seed.SeedError, "changed baseline"),
    ):
        invoke(token)
    backup = seed.STATE / "dump.rdb"
    backup.touch()
    with rejected(seed.SeedError, "Check snapshot"):
        invoke(token)
    backup.unlink()
    accounts.append("other@example.org")
    with rejected(seed.SeedError, "Selection changed"):
        seed.execute(None, accounts, token)
    accounts.pop()
    assert counts() == ["1", "3"]
    real = seed.learn

    def interrupt(*args):
        real(*args)
        raise InterruptedError

    with patch.object(seed, "learn", interrupt):
        try:
            invoke(token)
        except InterruptedError:
            pass
    assert counts() == ["2", "3"]
    with (
        patch.object(seed, "counts", return_value={"spam": 3, "ham": 3}),
        rejected(seed.SeedError, "Unexpected learning result"),
    ):
        invoke(token)
    # Simulate the legacy interruption with a missing preview cache ID.
    journal = seed.STATE / "progress.json"
    old = json.loads(journal.read_text())
    del old["confirmed"]
    seed.save(journal, old)
    with (
        patch.object(seed, "previous", return_value=""),
        patch.object(seed, "learn", side_effect=AssertionError),
    ):
        with rejected(seed.SeedError, "unresolved pending"):
            invoke(token)
        with rejected(seed.SeedError, "position"):
            invoke(token, 2)
        with (
            patch.object(seed, "counts", return_value={"spam": 3, "ham": 3}),
            rejected(seed.SeedError, "Cannot reconcile"),
        ):
            invoke(token, 1)
        with rejected(seed.SeedError, "Cannot reconcile"):
            invoke(token, skip=1)
        invoke(token, 1)
        with rejected(seed.SeedError, "position"):
            invoke(token, 1)
    with (
        patch.object(seed, "message", return_value=b"changed"),
        rejected(seed.SeedError, "Message changed"),
    ):
        invoke(token)
    assert counts() == ["2", "3"]
    # Rehearse a legacy pending duplicate and a second duplicate returned
    # by the controller. Neither may increment expected counts on restart.
    saved = json.loads(journal.read_text())
    seed.save(journal, dict(saved, pending=True))
    with (
        patch.object(seed, "previous", return_value=""),
        patch.object(seed, "learn", side_effect=AssertionError),
    ):
        invoke(token, skip=2)
        with rejected(seed.SeedError, "position"):
            invoke(token, skip=2)
    with (
        patch.object(seed, "learn", side_effect=[False, InterruptedError]),
        rejected(InterruptedError, ""),
    ):
        invoke(token)
    assert json.loads(journal.read_text())["duplicates"] == [2, 3]
    assert counts() == ["2", "3"]
    seed.save(journal, saved)
    with patch.object(seed, "previous", return_value=""):
        invoke(token)
    invoke(token)
    assert counts() == ["4", "4"]
    # Reuse a freshly learned spam fixture in the opposite direction.
    fixtures = {
        hashlib.sha256(entry.read_bytes()).hexdigest(): entry
        for entry in (base / "cur").iterdir()
    }
    with seed.trainer("ham") as submit:
        assert submit(fixtures[batch["train"]["spam"][0][1]].read_bytes()) is False
    assert counts() == ["4", "4"]


with tempfile.TemporaryDirectory(prefix="bayes") as directory:
    path = Path(directory) / "compose.json"
    path.write_text(json.dumps(stack))
    try:
        compose("up", "-d", "--wait", "--wait-timeout", "90")
        compose("exec", "-T", "rspamd", "rspamadm", "configtest")
        check_controller_access()
        scan(
            "TEST_SPAM",
            "The delivery driver will be arriving shortly with a special parcel for our neighbours down the road",
            "-u",
            "user@example.net",
        )
        assert not counts(), "authenticated message trained the classifier"
        scan(
            "TEST_SPAM",
            "Exclusive promotional discount available today only on special limited edition luxury watches and designer shoes",
        )
        assert counts() == ["1"], counts()
        scan(
            "TEST_HAM",
            "Please review the attached minutes before our monthly planning meeting on Wednesday afternoon in the conference room",
        )
        assert counts() == ["1", "1"], counts()
        check_automatic_filing()
        check_feedback()
        compose("start", "rspamd")
        compose(
            "exec",
            "-T",
            "rspamd",
            "sh",
            "-c",
            "for i in $(seq 1 30); do rspamc stat && exit 0; sleep 1; done; exit 1",
        )
        check_seed()
        redis("SAVE")
        # Reload a copy into an empty data volume.
        snapshot = str(Path(directory) / "dump.rdb")
        compose("cp", "redis_rspamd:/data/dump.rdb", snapshot)
        compose("down", "-v")
        compose("create", "redis_rspamd")
        compose("cp", snapshot, "redis_rspamd:/data/dump.rdb")
        compose("up", "-d", "--wait", "redis_rspamd")
        assert counts() == ["4", "4"], counts()
    except Exception:
        print(compose("logs", "--tail", "15", "dovecot", "rspamd"))
        raise
    finally:
        compose("down", "-v")


def check_neural():
    # Use the scanner HTTP protocol. The neural plugin ignores rspamc scans.
    port = int(compose("port", "rspamd", "11333").rsplit(":", 1)[1])

    def classify(label, size=3, ip="192.0.2.1", user=None, queued=True):
        headers = {"IP": ip, "From": "sender@example.org", "Rcpt": "test@example.net"}
        if queued:
            headers["Queue-Id"] = "TEST"
        if user:
            headers["User"] = user
        message = (
            f"From: sender@example.org\nTo: test@example.net\nSubject: TEST_{label}\n\n"
            + "hello world " * size
        )
        client = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
        try:
            client.request("POST", "/checkv2", message, headers)
            result = json.load(client.getresponse())
        finally:
            client.close()
        assert result["action"] == "no action", result
        assert f"TEST_{label}" in result["symbols"]
        return {
            k: v["score"]
            for k, v in result["symbols"].items()
            if k.startswith("NEURAL_")
        }

    excluded = [{"user": "tester@example.org"}, {"ip": "127.0.0.1"}, {"queued": False}]
    for options in excluded:
        assert not classify("SPAM", **options)
    assert not redis("--scan", "--pattern", "rn_*_set"), "internal mail trained the ANN"

    # Distinct lengths yield distinct feature vectors in each Redis set.
    for size in (3, 93, 183):
        for label in ("SPAM", "HAM"):
            classify(label, size)
    for label in ("spam", "ham"):
        assert redis("--scan", "--pattern", f"rn_*_{label}_set"), label

    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        time.sleep(2)
        if classify("SPAM") == {"NEURAL_OBS_SPAM": 0} and classify("HAM") == {
            "NEURAL_OBS_HAM": 0
        }:
            break
    else:
        raise AssertionError("Expected both zero-weight neural classifications")
    for options in excluded:
        assert not classify("SPAM", **options)


# Isolate neural training from the Bayes counter and restore checks above.
# Only the disposable scanner port is published on loopback.
services["rspamd"]["ports"] = ["127.0.0.1::11333"]
configs["rspamd_neural"]["content"] = (
    configs["rspamd_neural"]["content"].replace(
        "max_trains = 1000;",
        "max_trains = 2; learning_rate = 0.001; max_iterations = 100;",
    )
    + """
watch_interval = 2;
profile {
  default = ["TEST_HAM", "TEST_SPAM"];
}
"""
)
with tempfile.TemporaryDirectory(prefix="neural") as directory:
    path = Path(directory) / "compose.json"
    path.write_text(json.dumps(stack))
    try:
        compose("up", "-d", "--wait", "--wait-timeout", "90", "rspamd")
        check_neural()
    except Exception:
        print(compose("logs", "--tail", "30", "rspamd"))
        raise
    finally:
        compose("down", "-v")
