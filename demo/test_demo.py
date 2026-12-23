"""Offline checks for the one-command launcher and synthetic-only boundary."""

import io
import subprocess
import unittest
from contextlib import redirect_stderr
from unittest.mock import patch

from demo import mock, quick_demo, summary, web


class DemoTest(unittest.TestCase):
    def test_failed_dependency_stops_before_work(self):
        for index, problem, stage in (
            (0, FileNotFoundError("docker"), "Docker Engine"),
            (2, subprocess.CalledProcessError(1, "build"), "building images"),
            (3, subprocess.TimeoutExpired("up", 190), "service readiness"),
            (4, subprocess.CalledProcessError(1, "demo"), "Artifact verification"),
        ):
            with self.subTest(stage=stage), patch.object(subprocess, "run") as run:
                run.side_effect = [None] * index + [problem]
                errors = io.StringIO()
                with redirect_stderr(errors), self.assertRaises(SystemExit) as failed:
                    quick_demo.start()
                self.assertEqual(failed.exception.code, 1)
                self.assertIn(stage, errors.getvalue())
                self.assertIn("docker compose ps", errors.getvalue())
                self.assertEqual(run.call_count, index + 1)

    @patch.object(subprocess, "run")
    def test_bounded_readiness_before_running(self, run):
        quick_demo.start()
        commands = [c.args[0] for c in run.call_args_list]
        self.assertTrue(all(c.kwargs["timeout"] > 0 for c in run.call_args_list))
        self.assertIn("--wait-timeout", commands[3])
        self.assertIn("--wait", commands[3])
        self.assertEqual(commands[4][-1], "demo")

    def test_mock_is_deterministic_and_rejects_unknown_models(self):
        body = {"input": ["first", "second"], "model": "test-embed"}
        embeddings = mock.answer("/v1/embeddings", body)
        self.assertEqual(embeddings, mock.answer("/v1/embeddings", body))
        first, second = embeddings["data"]
        self.assertEqual(len(first["embedding"]), 1536)
        self.assertNotEqual(first["embedding"], second["embedding"])
        with self.assertRaises(ValueError):
            mock.answer("/v1/chat/completions", body)

    def test_examples_require_complete_billing_and_matching_artifacts(self):
        def artifacts():
            return {
                run: {"artifact_digest": "sha256:" + run * 64, "suite": "suite-" + run}
                for run in "ab"
            }

        ledger = "\n".join(
            f"{run}|{item['artifact_digest']}|" + row
            for run, item in artifacts().items()
            for row in (
                "ingestion|/v1/embeddings|1|21|0|t",
                "query|/v1/embeddings|5|105|0|t",
                "query|/v1/chat/completions|5|105|25|t",
            )
        )
        report = summary.combine(artifacts(), ledger)
        self.assertEqual(
            report["suite-a"]["mock_usage"]["query"],
            {"calls": 10, "input_tokens": 210, "output_tokens": 25},
        )
        self.assertNotIn("sha256:", str(report))
        for invalid in (
            ledger.replace("sha256:", "sha256:b", 1),
            ledger.replace("|t", "|f", 1),
            ledger.replace("|5|", "|4|", 1),
            ledger + "\n" + ledger.splitlines()[0],
            ledger.split("\n", 1)[1],
        ):
            with self.assertRaises(ValueError):
                summary.combine(artifacts(), invalid)

    def test_demo_edge_has_no_mutation_or_admin_proxy(self):
        root = "/api/v1/"
        for path in ("jobs", "session", "runs/" + "a" * 32 + "/events?after=cursor"):
            self.assertIsNotNone(web.ROUTES.fullmatch(root + path))
        for path in ("jobs?admin=true", "jobs/../reports", "disclosures", "grants"):
            self.assertIsNone(web.ROUTES.fullmatch(root + path))
        self.assertIsNone(web.HOST.fullmatch("localhost.example.com"))
        self.assertFalse(hasattr(web.Edge, "do_POST"))
