"""Offline checks for the one-command launcher and synthetic-only boundary."""

import io
import subprocess
import unittest
from contextlib import redirect_stderr
from unittest.mock import patch

from demo import mock, quick_demo, web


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

    def test_demo_edge_has_no_mutation_or_admin_proxy(self):
        root = "/api/v1/"
        for path in ("jobs", "session", "runs/" + "a" * 32 + "/events?after=cursor"):
            self.assertIsNotNone(web.ROUTES.fullmatch(root + path))
        for path in ("jobs?admin=true", "jobs/../reports", "disclosures", "grants"):
            self.assertIsNone(web.ROUTES.fullmatch(root + path))
        self.assertIsNone(web.HOST.fullmatch("localhost.example.com"))
        self.assertFalse(hasattr(web.Edge, "do_POST"))
