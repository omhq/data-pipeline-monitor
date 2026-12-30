import io
import json
import logging
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack, closing, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from incidents.database import connect
from investigator.runtime import investigation_worker
from investigator.runtime.deploy import PROJECT_ROOT
from legacy_monitor.definition import compile_definition
from legacy_monitor.log_rules.definition import flatten
from legacy_monitor.log_rules.matching import Matcher
from observations.console import configure_logging, write_json
from observations.yaml import load_yaml
from pipeline.logging_config import (
    configure_logging as configure_pipeline_logging,
)
from pipeline.logging_config import (
    log_event,
)

from .test_collector import event, ingest
from .test_executor import CONFIG
from .test_observation_rules import TEMPLATE


class LoggingTests(unittest.TestCase):
    def test_deferred_investigation_logs_only_safe_failure_metadata(
        self,
    ) -> None:
        with closing(connect(":memory:")) as ledger:
            ingest(ledger, [event()], 10000)

            with (
                patch.object(
                    investigation_worker,
                    "investigate",
                    side_effect=RuntimeError("private provider response"),
                ),
                self.assertLogs(
                    investigation_worker.LOGGER, level=logging.WARNING
                ) as logs,
            ):
                investigation_worker.investigate_next(ledger, CONFIG)

            self.assertIn("error_type=RuntimeError", logs.output[0])
            self.assertNotIn(
                "private provider response", "\n".join(logs.output)
            )
            self.assertEqual(
                tuple(
                    ledger.execute(
                        "SELECT status, attempts FROM incidents"
                    ).fetchone()
                ),
                ("pending", 1),
            )

    def test_host_logging_is_idempotent_and_keeps_json_stdout_clean(
        self,
    ) -> None:
        stdout = io.StringIO()
        stderr = io.StringIO()

        with (
            patch.object(logging.root, "handlers", []),
            patch.object(logging.root, "level", logging.WARNING),
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            configure_logging()
            configure_logging()
            logging.getLogger("investigator.test").info("Collector ready")
            write_json({"ready": True})
            self.assertEqual(len(logging.root.handlers), 1)

            for handler in logging.root.handlers:
                handler.close()

        self.assertEqual(json.loads(stdout.getvalue()), {"ready": True})
        self.assertRegex(
            stderr.getvalue(),
            r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ INFO "
            r"investigator\.test: Collector ready\n$",
        )

    def test_pipeline_json_remains_matchable_without_duplicate_root_logs(
        self,
    ) -> None:
        stdout = io.StringIO()
        root_output = io.StringIO()
        root_handler = logging.StreamHandler(root_output)

        with ExitStack() as stack:
            for namespace in ("pipeline", "producer", "processor"):
                logger = logging.getLogger(namespace)
                for field, value in (
                    ("handlers", []),
                    ("level", logging.NOTSET),
                    ("propagate", True),
                ):
                    stack.enter_context(patch.object(logger, field, value))

            stack.enter_context(
                patch.object(logging.root, "handlers", [root_handler])
            )
            stack.enter_context(redirect_stdout(stdout))
            configure_pipeline_logging()
            configure_pipeline_logging()
            payload = {
                "pipeline": "synthetic-loader",
                "status": "failed",
                "run_id": "a" * 24,
                "message": "Untrusted text\nwith a second line",
            }

            for name in (
                "pipeline.processor.processing",
                "processor.processing",
            ):
                log_event(
                    logging.getLogger(name), payload, level=logging.ERROR
                )

            self.assertEqual(len(logging.getLogger("pipeline").handlers), 1)
            self.assertEqual(len(logging.getLogger("processor").handlers), 1)
            self.assertNotIn("level", payload)

            for namespace in ("pipeline", "producer", "processor"):
                for handler in logging.getLogger(namespace).handlers:
                    handler.close()

        root_handler.close()
        self.assertEqual(root_output.getvalue(), "")
        lines = stdout.getvalue().splitlines()
        self.assertEqual(len(lines), 2)
        rules = flatten(compile_definition(load_yaml(TEMPLATE)).log_rules)

        with Matcher(rules) as matcher:
            matches = matcher.match(lines)

        for line, matched in zip(lines, matches):
            event = json.loads(line)
            self.assertEqual(event["level"], "ERROR")
            self.assertEqual(event["status"], "failed")
            self.assertEqual(event["message"], payload["message"])
            self.assertIn("synthetic_loader.processor_failed", matched)

    def test_preview_returns_json_matches(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            text = Path(directory) / "log.txt"
            text.write_text(
                '{"pipeline":"synthetic-loader","status":"failed"}'
            )
            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "legacy_monitor.log_rules.preview",
                    "--definition",
                    str(TEMPLATE),
                    "--log",
                    "processor_logs",
                    "--text",
                    str(text),
                ],
                cwd=PROJECT_ROOT,
                capture_output=True,
                text=True,
                timeout=10,
            )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            json.loads(result.stdout)["synthetic_loader.processor_failed"][
                "severity"
            ],
            "error",
        )
        self.assertEqual(result.stderr, "")
