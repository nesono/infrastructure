"""Exercise the deployment's Bayes configuration with disposable Docker volumes."""

import json
import subprocess
import tempfile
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
    "volumes": {"redis_rspamd_data": {}, "rspamd_data": {}},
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


with tempfile.TemporaryDirectory(prefix="bayes") as directory:
    path = Path(directory) / "compose.json"
    path.write_text(json.dumps(stack))
    try:
        compose("up", "-d", "--wait", "--wait-timeout", "90")
        compose("exec", "-T", "rspamd", "rspamadm", "configtest")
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
        redis("SAVE")
        # Reload a copy into an empty data volume.
        snapshot = str(Path(directory) / "dump.rdb")
        compose("cp", "redis_rspamd:/data/dump.rdb", snapshot)
        compose("down", "-v")
        compose("create", "redis_rspamd")
        compose("cp", snapshot, "redis_rspamd:/data/dump.rdb")
        compose("up", "-d", "--wait", "redis_rspamd")
        assert counts() == ["1", "1"], counts()
    finally:
        compose("down", "-v")
