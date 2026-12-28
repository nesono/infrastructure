"""Synthetic, independent syslog and Docker records. No production fixtures."""

import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from roles.compose.files.rspamd import compare

START = 1704110400
END = START + 3600
MID = "private@example.test"


def log(event, offset=60):
    return (
        time.strftime("%b %d %H:%M:%S", time.localtime(START + offset))
        + " host "
        + event
    )


def postfix(event, qid="ABC123", offset=60):
    service = "smtpd" if event.startswith("client=") else "cleanup"
    return log(
        f"postfix[4]: Jan  1 12:01:00 host postfix/{service}[3]: {qid}: {event}", offset
    )


def sa(flag=".", offset=61):
    return log(
        f"spamd[1]: spamd: result: {flag}  0 - TEST scantime=0.25,size=200,user=secret,mid=<{MID}>,autolearn=no",
        offset,
    )


def scan(score=6, symbols="", offset=60):
    return (
        compare.utc(START + offset)
        + f" task; rspamd_task_write_log: id: <{MID}>, qid: <ABC123>, ip: 192.0.2.1, "
        f"(default: F (no action): [{score}/nan] [{symbols}]), len: 200, time: 12.30ms, digest: secret"
    )


def mail():
    return [postfix("client=private"), postfix(f"message-id=<{MID}>"), sa()]


class ComparisonTest(unittest.TestCase):
    def test_pairing_scores_and_privacy(self):
        logs = mail() + [
            log("postfix[3]: " + sa()),
            postfix("milter-reject: END-OF-MESSAGE from private: 5.7.1 DMARC policy"),
        ]
        report = compare.compare(logs, [scan()], START, END)
        self.assertEqual(report["matched_percent"], 100)
        self.assertEqual(
            report["end_of_message_rejections"], {"dmarc": 1, "matched": 1}
        )
        values = report["matched"]["no_bayes_contribution"]
        self.assertEqual(values["thresholds"][5], {"rspamd_only": 1})
        self.assertEqual(values["thresholds"][10], {"neither": 1})
        self.assertEqual(values["sa_ms"]["median"], 250)
        self.assertEqual(values["rspamd_ms"]["median"], 12.3)
        for token in ("ABC123", "private", "secret", "192.0.2.1", "example.test"):
            self.assertNotIn(token, json.dumps(report))

    def test_ambiguity_and_missing_evidence(self):
        for extra, scans, reason in [
            ([sa()], [scan()], "multiple_sa"),
            ([], [scan(), scan()], "duplicate_rspamd"),
            (
                [postfix(f"message-id=<{MID}>", "DEF123")],
                [scan()],
                "ambiguous_or_mismatched_id",
            ),
            ([], [scan().replace(MID, "other")], "ambiguous_or_mismatched_id"),
            ([postfix("client=second")], [scan()], "ambiguous_queue"),
            ([], [], "missing_rspamd"),
        ]:
            with self.subTest(reason=reason):
                report = compare.compare(mail() + extra, scans, START, END)
                self.assertEqual(report["traffic"]["matched"], 0)
                self.assertGreater(report["gaps"][reason], 0)

    def test_exclusions_and_rejections(self):
        lines = [
            postfix("client=host, sasl_username=secret"),
            postfix("client=public", "OTHER"),
            postfix("milter-reject: END-OF-MESSAGE from host: 5.0.0", "OTHER"),
        ]
        report = compare.compare(lines, [scan()], START, END)
        self.assertEqual(
            report["traffic"], {"authenticated_excluded": 1, "inbound": 1, "matched": 0}
        )
        self.assertEqual(report["end_of_message_rejections"], {"other_milter": 1})

    def test_window_and_redis_independent_signals(self):
        lines = mail()[:2] + [sa("Y", -2)]
        scans = [scan(-2, "BAYES_HAM(-2.00){},NEURAL_OBS_SPAM(0.00){}")]
        result = compare.compare(lines, scans, START, END)
        group = result["matched"]["bayes_contributed"]
        self.assertEqual(group["neural"]["spam"], 1)
        self.assertEqual(group["thresholds"][5], {"sa_only": 1})
        self.assertFalse(compare.compare(lines, scans, START - 3600, START)["matched"])
        self.assertTrue(
            compare.compare(mail()[:2] + [sa("Y", 800)], scans, START, END)["gaps"][
                "missing_sa"
            ]
        )

    def test_expiry_runs_even_when_collection_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "2000010100.json").touch()
            with (
                patch.object(compare, "collect", side_effect=RuntimeError),
                self.assertRaises(RuntimeError),
            ):
                compare.record(root, END)
            self.assertEqual(compare.reports(root), [])

    def test_archive_is_idempotent_and_expires_only_reports(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "2000010100.json").touch()
            (root / "keep.json").touch()
            first = compare.compare(mail(), [scan()], START, END)
            second = compare.compare(mail(), [scan(16, "BAYES_SPAM(1.2)")], START, END)
            second.update(
                start_utc=compare.utc(END + 3600),
                end_utc_exclusive=compare.utc(END + 7200),
            )
            with patch.object(
                compare, "collect", side_effect=[first, second]
            ) as collect:
                compare.record(root, END)
                compare.record(root, END)
                compare.record(root, END + 7200)
                self.assertEqual(collect.call_count, 2)
            result = compare.rollup(root)
            self.assertEqual(result["traffic"]["matched"], 2)
            self.assertEqual(len(result["periods"]), 2)
            self.assertEqual(result["missing_hours_between_reports"], 1)
            self.assertEqual(
                result["periods"]["from_first_observed_bayes_hour"]["thresholds"]["15"],
                {"rspamd_only": 1},
            )
            self.assertEqual(len(compare.reports(root)), 2)
            self.assertTrue((root / "keep.json").exists())

    def test_private_review_uses_one_cutoff_and_redacts_by_default(self):
        for cutoff in compare.THRESHOLDS:
            report = compare.compare(
                mail(), [scan(15)], START, END, compare.Review(cutoff)
            )
            (row,) = report["disagreements"]
            self.assertEqual(row["direction"], "rspamd_only")
            self.assertEqual(row["time_utc"], compare.utc(START + 60))
            for token in (MID, "ABC123", "secret", "private", "192.0.2.1"):
                self.assertNotIn(token, json.dumps(report))
        logs = mail()[:-1] + [sa("Y")]
        report = compare.compare(
            logs, [scan()], START, END, compare.Review(10, "sa_only", True)
        )
        self.assertEqual(report["disagreements"][0]["message_id"], f"<{MID}>")
        for review in (compare.Review(10, "rspamd_only"), compare.Review(5)):
            self.assertFalse(
                compare.compare(logs, [scan()], START, END, review)["disagreements"]
            )

    def test_review_skips_ambiguous_missing_and_authenticated_events(self):
        for logs in (
            mail() + [sa()],
            mail()[:-1],
            [postfix("client=x, sasl_username=private")] + mail()[1:],
        ):
            report = compare.compare(
                logs, [scan(16)], START, END, compare.Review(show_ids=True)
            )
            self.assertFalse(report["disagreements"])
            self.assertIn("warning", report)

    def test_review_cli_rejects_archive_and_redirected_ids(self):
        for options in (
            ["--record"],
            ["--summary"],
            ["--show-ids"],
            ["--end-utc", "invalid"],
        ):
            with (
                patch("sys.argv", ["compare", "--disagreements", *options]),
                patch("sys.stdout.isatty", return_value=False),
                patch("sys.stderr"),
                patch.object(compare, "record") as record,
                patch.object(compare, "collect") as collect,
            ):
                with self.assertRaises(SystemExit) as error:
                    compare.main()
                self.assertEqual(error.exception.code, 2)
                record.assert_not_called()
                collect.assert_not_called()

    def test_review_window(self):
        with (
            patch(
                "sys.argv",
                [
                    "compare",
                    "--disagreements",
                    "--hours",
                    "1",
                    "--end-utc",
                    "2024-01-01T13:00:00Z",
                ],
            ),
            patch("time.time", return_value=END + 600),
            patch.object(compare, "oldest_syslog", return_value=START + 1),
            patch.object(compare, "collect", return_value={}) as collect,
            patch("builtins.print") as output,
        ):
            compare.main()
            collect.assert_called_once_with(START, END, compare.Review())
            self.assertIn("coverage_warning", json.loads(output.call_args.args[0]))

    def test_review_rejects_unavailable_windows(self):
        for end in (END + 601, END + 1, END - compare.HOURS * 3600 - 1, END - 3600):
            stamp = compare.utc(end).replace("+00:00", "Z")
            with (
                patch("sys.argv", ["compare", "--disagreements", "--end-utc", stamp]),
                patch("sys.stderr"),
                patch("time.time", return_value=END + 600),
                patch.object(compare, "oldest_syslog", return_value=START),
                patch.object(compare, "collect") as collect,
                self.assertRaises(SystemExit) as error,
            ):
                compare.main()
            self.assertEqual(error.exception.code, 2)
            collect.assert_not_called()

    def test_oldest_available_syslog(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "syslog"
            path.write_text("invalid\n" + log("event") + "\n")
            with (
                patch.object(compare, "SYSLOGS", [path.with_suffix(".1"), path]),
                patch("time.time", return_value=END),
            ):
                self.assertEqual(compare.oldest_syslog(), START + 60)
