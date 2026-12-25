"""Offline evidence and failure-path checks for the published development results."""

import json
import unittest
from pathlib import Path
from unittest.mock import patch

import run
from report import summarize
from stack import Stack


def observations():
    return json.loads(Path(__file__).with_name("measurements.json").read_text())


class MeasurementsTest(unittest.TestCase):
    def test_recompute_checked_in_report(self):
        data = observations()
        self.assertEqual(summarize(data), data["summary"])
        self.assertNotRegex(
            json.dumps(data), r"Bearer |/Users/|job_id|run_id|messages|proxy-secret"
        )

    def test_clean_checkout_reproduces_workload_with_fresh_runs(self):
        data = json.loads(Path(__file__).with_name("reproduction.json").read_text())
        self.assertEqual(data["fixtures"], observations()["fixtures"])
        self.assertNotEqual(data["measured_at"], observations()["measured_at"])
        self.assertEqual(summarize(data), data["summary"])

    def test_reject_unverifiable_or_non_development_results(self):
        for key, column, value in (
            ("fixtures", "manifest", "0" * 64),
            ("throughput", "verified", 3),
            ("throughput", "cache_hits", 1),
            ("throughput", "peak", 2),
            ("recovery", "signal", 15),
            ("recovery", "repeat_checkpoint_calls", 1),
            ("recovery", "resolution", "UNCONFIRMED"),
            ("recovery", "preserved", 4),
            ("recovery", "verify_run", "invalid"),
        ):
            data = observations()
            data[key][0][column] = value
            with self.subTest(key=key, column=column), self.assertRaises(RuntimeError):
                summarize(data)
        for key in observations()["sealed"]:
            data = observations()
            data["sealed"][key] = 1
            with self.subTest(key=key), self.assertRaises(RuntimeError):
                summarize(data)

    def test_reject_missing_breaker_transitions_retry_errors_and_excess_quota(self):
        data = observations()
        data["gateway"]["breaker"].pop()
        with self.assertRaises(RuntimeError):
            summarize(data)
        data = observations()
        data["gateway"]["spike_504"]["retries"] += 1
        with self.assertRaises(RuntimeError):
            summarize(data)
        data = observations()
        data["gateway"]["quota"]["bursts"][0]["accepted"] = 24
        with self.assertRaises(RuntimeError):
            summarize(data)

    def test_never_clear_other_redis_keys(self):
        with patch.object(Stack, "dc", return_value="gateway:quota:other") as call:
            with self.assertRaises(RuntimeError):
                Stack().clear_responses()
            self.assertEqual(call.call_count, 1)
            self.assertIn("--scan", call.call_args.args)

    def test_failure_closes_only_a_disposable_project(self):
        with patch.dict(
            "os.environ", COMPOSE_PROJECT_NAME="production", DEMO_PORT="8080"
        ):
            stack = Stack()
        self.assertRegex(stack.name, r"^rag-dev-bench-[0-9a-f]{12}$")
        self.assertEqual(stack.env["DEMO_PORT"], "0")
        with patch.object(run, "Stack") as project:
            instance = project.return_value
            instance.start.side_effect = OSError("missing stack")
            with self.assertRaises(OSError):
                run.main()
            instance.close.assert_called_once()
            instance.task.assert_not_called()
