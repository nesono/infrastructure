#!/usr/bin/env python3
"""Compare inbound scans on green. Aggregate by default, with optional private disagreement review."""

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from statistics import mean, median

UTC = timezone.utc  # noqa: UP017 - support Python 3.10
COMPOSE = ["docker", "compose", "-f", "/svc/volumes/docker-compose/docker-compose.yaml"]
SKEW = 300
ARCHIVE = Path("/var/lib/rspamd-comparison")
HOURS = 42 * 24
THRESHOLDS = (5, 10, 15)
POSTFIX = re.compile(
    r"\bpostfix/(smtpd|cleanup)\[\d+\]: ([A-Za-z0-9]+): (client=|message-id=|milter-reject: END-OF-MESSAGE)"
)
RESULT = re.compile(r"^\S+ spamd\[\d+\]: spamd: result: ([.Y])\s+(-?\d+(?:\.\d+)?)\s")
SCAN = re.compile(r"rspamd_task_write_log: id: <([^>]*)>, qid: <?([a-zA-Z0-9]+)>?,")
METRIC = re.compile(r"\(default: . \([^)]*\): \[(-?\d+(?:\.\d+)?)/")
BAYES = re.compile(r"\bBAYES_(?:SPAM|HAM)\((-?[0-9.]+)\)")


def utc(t):
    return datetime.fromtimestamp(t, UTC).isoformat()


def timestamp(line):
    return datetime.fromisoformat(line[:19]).replace(tzinfo=UTC).timestamp()


def syslog_time(line, end):
    # Traditional rsyslog timestamps use the host's local time and omit the year.
    year = time.localtime(end).tm_year
    stamp = datetime.strptime(f"{year} {line[:15]}", "%Y %b %d %H:%M:%S")
    if stamp.timestamp() > end + 86400:
        stamp = stamp.replace(year=year - 1)
    return stamp.timestamp()


def nearby(rows, t, limit=SKEW):
    return [value for when, value in rows if abs(when - t) <= limit]


def summary(values):
    if not values:
        return None
    values = sorted(values)
    return {
        "n": len(values),
        "min": values[0],
        "mean": mean(values),
        "median": median(values),
        "p95": values[(95 * len(values) - 1) // 100],
        "max": values[-1],
    }


@dataclass(frozen=True)
class Review:
    threshold: int = 10
    direction: str = "either"
    show_ids: bool = False


def verdict(score, flagged, threshold):
    if score >= threshold:
        return "both" if flagged else "rspamd_only"
    return "sa_only" if flagged else "neither"


def compare(system, scanner, start, end, review=None):
    disagreements = []
    # Delivery time defines the window. Keep neighbouring evidence so a scan
    # crossing the window edge is neither lost nor matched to two deliveries.
    clients = defaultdict(list)
    ids = defaultdict(list)
    spamd = defaultdict(list)
    scans = defaultdict(list)
    rejections = defaultdict(list)
    mail_ids = defaultdict(list)
    gaps = Counter()
    for line in system:
        if "spamd: result:" in line:
            result = RESULT.match(line[16:])
            if not result:
                # The Postfix container also forwards a second copy.
                if (
                    re.match(r"^\S+ spamd\[\d+\]:", line[16:])
                    and start <= syslog_time(line, end) < end
                ):
                    gaps["sa_unparsed"] += 1
                continue
            t = syslog_time(line, end)
            if not start - 2 * SKEW <= t < end + 2 * SKEW:
                continue
            mid = re.search(r",mid=<([^>]+)>", line)
            latency = re.search(r"\bscantime=([0-9.]+)", line)
            if not mid:
                if start <= t < end:
                    gaps["sa_missing_id"] += 1
                continue
            spamd[mid[1]].append(
                (
                    t,
                    (
                        result[1] == "Y",
                        float(result[2]),
                        float(latency[1]) * 1000 if latency else None,
                    ),
                )
            )
        elif "postfix/" in line:
            event = POSTFIX.search(line)
            if not event:
                continue
            t = syslog_time(line, end)
            if not start - 2 * SKEW <= t < end + 2 * SKEW:
                continue
            _, qid, kind = event.groups()
            rest = line[event.end() :]
            if kind == "client=":
                clients[qid].append((t, "sasl_username=" in rest))
            elif kind == "message-id=":
                mid = re.match(r"<([^>]*)>", rest)
                if mid and mid[1]:
                    ids[qid].append((t, mid[1]))
                    mail_ids[mid[1]].append((t, qid))
            else:
                rejections[qid].append((t, "DMARC" in rest.split(";")[0]))
    first_scan = None
    for line in scanner:
        if "rspamd_task_write_log:" not in line:
            continue
        t = timestamp(line)
        if not start - 2 * SKEW <= t < end + 2 * SKEW:
            continue
        if first_scan is None:
            first_scan = utc(t // 3600 * 3600)
        header = SCAN.search(line)
        score = METRIC.search(line)
        if not header or not score:
            if start <= t < end:
                gaps["rspamd_unparsed"] += 1
            continue
        mid, qid = header.groups()
        latency = re.search(r", time: ([0-9.]+)ms", line)
        bayes = BAYES.search(line)
        scans[qid].append(
            (
                t,
                (
                    mid,
                    float(score[1]),
                    float(latency[1]) if latency else None,
                    bool(bayes and float(bayes[1]) != 0),
                    "NEURAL_OBS_SPAM(" in line,
                    "NEURAL_OBS_HAM(" in line,
                    ", user: " in line,
                ),
            )
        )
    totals = Counter(inbound=0, matched=0, authenticated_excluded=0)
    rejected = Counter()
    groups = defaultdict(list)
    for qid, entries in clients.items():
        for t, authenticated in entries:
            if not start <= t < end:
                continue
            if authenticated:
                totals["authenticated_excluded"] += 1
                continue
            totals["inbound"] += 1
            if len(nearby(entries, t, 2 * SKEW)) != 1:
                gaps["ambiguous_queue"] += 1
                continue
            rejects = nearby(rejections[qid], t)
            if rejects:
                rejected["dmarc" if any(rejects) else "other_milter"] += 1
            matches = nearby(scans[qid], t)
            if len(matches) != 1:
                gaps["duplicate_rspamd" if matches else "missing_rspamd"] += 1
                continue
            mid, rs, rt, bayes, ns, nh, user = matches[0]
            if user:
                gaps["rspamd_authenticated"] += 1
                continue
            mids = nearby(ids[qid], t)
            if not mids or not mid or mid == "undef":
                gaps["missing_id"] += 1
                continue
            if mids != [mid] or nearby(mail_ids[mid], t, 2 * SKEW) != [qid]:
                gaps["ambiguous_or_mismatched_id"] += 1
                continue
            verdicts = nearby(spamd[mid], t)
            if len(verdicts) != 1:
                gaps["multiple_sa" if verdicts else "missing_sa"] += 1
                continue
            flagged, sa, st = verdicts[0]
            totals["matched"] += 1
            if review:
                direction = verdict(rs, flagged, review.threshold)
                if direction in ("rspamd_only", "sa_only") and review.direction in (
                    "either",
                    direction,
                ):
                    row = {
                        "time_utc": utc(t),
                        "direction": direction,
                        "rspamd_score": rs,
                        "sa_logged_score": sa,
                        "sa_flagged": flagged,
                        "rejected": bool(rejects),
                    }
                    if review.show_ids:
                        row["message_id"] = f"<{mid}>"
                    disagreements.append(row)
            if rejects:
                rejected["matched"] += 1
            groups["bayes_contributed" if bayes else "no_bayes_contribution"].append(
                (rs, sa, flagged, rt, st, ns, nh)
            )
    gaps["orphan_rejection"] = sum(
        1
        for q, rows in rejections.items()
        for t, _ in rows
        if start <= t < end and not nearby(clients.get(q, []), t)
    )
    gaps["orphan_rspamd"] = sum(
        1
        for q, rows in scans.items()
        for t, _ in rows
        if start <= t < end and not nearby(clients.get(q, []), t)
    )
    gaps["orphan_sa"] = sum(
        1
        for m, rows in spamd.items()
        for t, _ in rows
        if start <= t < end and not nearby(mail_ids.get(m, []), t)
    )
    report = {
        "start_utc": utc(start),
        "end_utc_exclusive": utc(end),
        "first_scan_hour_in_padded_window_utc": first_scan,
        "traffic": dict(totals),
        "matched_percent": coverage(totals),
        "gaps": dict(gaps),
        "end_of_message_rejections": dict(rejected),
    }
    if review:
        report.update(
            threshold=review.threshold,
            direction=review.direction,
            disagreements=sorted(disagreements, key=lambda row: row["time_utc"]),
        )
        if (
            not totals["inbound"]
            or totals["matched"] != totals["inbound"]
            or any(gaps.values())
        ):
            report["warning"] = (
                "No inbound traffic or incomplete matching. Check log retention and gaps."
            )
    else:
        report["matched"] = {k: metrics(rows) for k, rows in groups.items()}
    return report


def coverage(totals):
    return (
        round(100 * totals["matched"] / totals["inbound"], 1)
        if totals["inbound"]
        else None
    )


def metrics(rows):
    rs, sa, flagged, rt, st, ns, nh = zip(*rows)
    return {
        "rspamd_score": summary(rs),
        "sa_logged_score": summary(sa),
        "rspamd_ms": summary([v for v in rt if v is not None]),
        "sa_ms": summary([v for v in st if v is not None]),
        "neural": {"spam": sum(ns), "ham": sum(nh)},
        "thresholds": {
            threshold: dict(
                Counter(
                    verdict(score, flag, threshold) for score, flag in zip(rs, flagged)
                )
            )
            for threshold in THRESHOLDS
        },
    }


SYSLOGS = (Path("/var/log/syslog.1"), Path("/var/log/syslog"))


def oldest_syslog():
    now = time.time()
    for path in SYSLOGS:
        if path.exists():
            with path.open(errors="replace") as log:
                for line in log:
                    try:
                        return syslog_time(line, now)
                    except ValueError:
                        continue
    sys.exit("No readable syslog timestamps for review.")


def system_lines(start):
    for path in SYSLOGS:
        if path.suffix and (
            not path.exists() or path.stat().st_mtime < start - 2 * SKEW
        ):
            continue
        with path.open(errors="replace") as log:
            for line in log:
                if (
                    "spamd: result:" in line
                    or "postfix/cleanup[" in line
                    or "postfix/smtpd[" in line
                ):
                    yield line


def collect(start, end, review=None):
    cmd = COMPOSE + [
        "logs",
        "--no-color",
        "--no-log-prefix",
        "--timestamps",
        "--since",
        utc(start - 2 * SKEW),
        "--until",
        utc(end + 2 * SKEW),
        "rspamd",
    ]
    with subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        errors="replace",
    ) as proc:
        result = compare(system_lines(start), proc.stdout, start, end, review)
        if proc.wait():
            raise RuntimeError("Cannot read scanner logs")
    if not review:
        result["resources_now"] = resources()
    return result


def resources():
    # Postfix includes spamd and other milters. These are point samples.
    def run(args):
        return subprocess.check_output(
            args, stderr=subprocess.DEVNULL, text=True, timeout=15
        ).strip()

    try:
        ids = {
            run(COMPOSE + ["ps", "-q", name])[:12]: name
            for name in ("postfix", "rspamd")
        }
        if "" in ids or len(ids) != 2:
            return None
        stats = run(
            [
                "docker",
                "stats",
                "--no-stream",
                "--format",
                "{{.ID}} {{.CPUPerc}} {{.MemUsage}}",
                *ids,
            ]
        )
        samples = {}
        for line in stats.splitlines():
            cid, cpu, mem, *_ = line.split()
            if cid in ids and re.fullmatch(r"[0-9.]+[KMGTP]?i?B", mem):
                samples[ids[cid]] = {
                    "cpu_percent": float(cpu.rstrip("%")),
                    "memory": mem,
                }
        return samples or None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def reports(directory):
    return sorted(directory.glob("[0-9]" * 10 + ".json"))


def record(directory, end):
    cutoff = time.strftime("%Y%m%d%H.json", time.gmtime(end - HOURS * 3600))
    for path in reports(directory):
        if path.name < cutoff:
            path.unlink()

    # One immutable file per complete UTC hour. Retries preserve earlier coverage.
    start = end - 3600
    destination = directory / time.strftime("%Y%m%d%H.json", time.gmtime(start))
    if not destination.exists():
        result = collect(start, end)
        with tempfile.NamedTemporaryFile(mode="w", dir=directory) as tmp:
            json.dump(result, tmp)
            tmp.flush()
            os.link(tmp.name, destination)


def rollup(directory):
    files = reports(directory)
    if not files:
        raise ValueError("No hourly reports")
    totals = Counter()
    gaps = Counter()
    rejects = Counter()
    periods = {}
    missing_hours = 0
    last_end = None
    phase = "before_first_observed_bayes"
    for path in files:
        row = json.loads(path.read_text())
        if last_end is not None:
            missing_hours += int((timestamp(row["start_utc"]) - last_end) / 3600)
        last_end = timestamp(row["end_utc_exclusive"])
        totals.update(row["traffic"])
        gaps.update(row["gaps"])
        rejects.update(row["end_of_message_rejections"])
        if "bayes_contributed" in row["matched"]:
            phase = "from_first_observed_bayes_hour"
        period = periods.setdefault(
            phase,
            {
                "hours": 0,
                "start_utc": row["start_utc"],
                "matched": 0,
                "measurements": {},
                "thresholds": defaultdict(Counter),
                "neural": Counter(),
            },
        )
        period["hours"] += 1
        period["matched"] += row["traffic"]["matched"]
        for group in row["matched"].values():
            period["neural"].update(group["neural"])
            # Weight hourly means by observations. Percentiles stay hourly.
            for field in ("rspamd_score", "sa_logged_score", "rspamd_ms", "sa_ms"):
                value = group[field]
                if value:
                    stat = period["measurements"].setdefault(field, {"n": 0, "mean": 0})
                    stat["mean"] = (
                        stat["mean"] * stat["n"] + value["mean"] * value["n"]
                    ) / (stat["n"] + value["n"])
                    stat["n"] += value["n"]
            for cutoff, counts in group["thresholds"].items():
                period["thresholds"][cutoff].update(counts)
    return {
        "hours_recorded": len(files),
        "missing_hours_between_reports": missing_hours,
        "end_utc_exclusive": row["end_utc_exclusive"],
        "traffic": totals,
        "matched_percent": coverage(totals),
        "gaps": gaps,
        "end_of_message_rejections": rejects,
        "periods": periods,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--record",
        action="store_true",
        help="archive the last complete UTC hour with a 10-minute delay",
    )
    mode.add_argument(
        "--summary", action="store_true", help="summarize the retained hourly reports"
    )
    mode.add_argument(
        "--hours", type=int, choices=range(1, 25), default=24, metavar="1..24"
    )
    parser.add_argument(
        "--disagreements",
        action="store_true",
        help="review matched disagreements from live logs",
    )
    parser.add_argument(
        "--threshold",
        type=int,
        choices=THRESHOLDS,
        help="Rspamd cutoff for review (default 10)",
    )
    parser.add_argument("--direction", choices=("either", "rspamd_only", "sa_only"))
    parser.add_argument(
        "--show-ids",
        action="store_true",
        help="include Message-IDs on a private terminal",
    )
    parser.add_argument(
        "--end-utc", metavar="YYYY-MM-DDTHH:MM:SSZ", help="exclusive review window end"
    )
    args = parser.parse_args()
    if not args.disagreements and (
        args.threshold or args.direction or args.show_ids or args.end_utc is not None
    ):
        parser.error("review options require --disagreements")
    end = int(time.time()) - 2 * SKEW
    if args.disagreements:
        if args.record or args.summary:
            parser.error("review cannot read or write the archive")
        if args.show_ids and not sys.stdout.isatty():
            parser.error("--show-ids requires a private terminal")
        if args.end_utc is not None:
            try:
                requested = (
                    datetime.strptime(args.end_utc, "%Y-%m-%dT%H:%M:%SZ")
                    .replace(tzinfo=UTC)
                    .timestamp()
                )
            except ValueError:
                parser.error("use YYYY-MM-DDTHH:MM:SSZ")
            if requested > end or requested < end - HOURS * 3600:
                parser.error(
                    "choose a completed window ending within 42 days and at least 10 minutes ago"
                )
            end = requested
        review = Review(args.threshold or 10, args.direction or "either", args.show_ids)
        start = end - args.hours * 3600
        oldest = oldest_syslog()
        if end <= oldest:
            parser.error(f"window predates available syslog starting at {utc(oldest)}")
        report = collect(start, end, review)
        if start < oldest:
            report["coverage_warning"] = (
                f"Partial window. Available syslog starts at {utc(oldest)}."
            )
        print(json.dumps(report, indent=2))
        return
    if args.record:
        record(ARCHIVE, end // 3600 * 3600)
        return
    result = rollup(ARCHIVE) if args.summary else collect(end - args.hours * 3600, end)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        sys.exit(
            f"Report unavailable ({type(error).__name__}). Check syslog, Docker services, timestamps and archive permissions."
        )
