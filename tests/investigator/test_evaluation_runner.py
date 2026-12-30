import io
import json
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing, redirect_stdout
from pathlib import Path
from typing import Any
from unittest.mock import patch

from collector.definition import plan, resolve_sources
from collector.registered import CONNECTORS
from evals import run_live_cases as runner
from incidents.database import connect
from incidents.queue import claim, finish
from investigator.runtime.deploy import PROJECT_ROOT
from legacy_monitor import pool
from observations.files import install_bytes
from observations.subscriptions import manifest
from observations.yaml import dump_yaml

from .test_collector import RUN, detected, event, finding, ingest
from .test_executor import CONFIG
from .test_observation_rules import definition


class EvaluationRunnerTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.findings = self.root / "findings"
        self.findings.mkdir()
        self.config = self.root / "executor.json"
        self.config.write_text(json.dumps(CONFIG))
        self.observations = self.root / "operator-rules.yaml"
        value = definition()
        install_bytes(self.observations, dump_yaml(value))
        self.rule_definition = self.root / "rules.json"
        self.rule_definition.write_text(json.dumps(value))
        self.collection_plan = self.root / "collection.json"
        self.collection_plan.write_text(
            json.dumps(
                plan(
                    resolve_sources(
                        {
                            "version": 2,
                            "sources": {
                                "processor_logs": {
                                    "connector": "cloudwatch_logs",
                                    "region": CONFIG["region"],
                                    "location": CONFIG["log_group"],
                                }
                            },
                        },
                        CONNECTORS.configure(CONFIG),
                    ),
                    (manifest(value),),
                )
            )
        )
        self.state = self.root / "state"
        self.state.mkdir()
        self.case = {"case": "malformed", "run_id": RUN}
        self.database = self.findings / "incidents.sqlite3"

        with closing(connect(self.database)) as ledger:
            ingest(ledger, [event()], 10000)

        self.report = finding()
        self.report["evidence"][0].update(
            sha256="a" * 64, session_id="test-session"
        )
        self.report["evidence_warnings"] = []

    def run_case(self) -> dict[str, Any]:
        return runner.run_case(
            self.case,
            config=self.config,
            collection_plan=self.collection_plan,
            log_rules=self.rule_definition,
            state=self.state,
            findings=self.findings,
            code=PROJECT_ROOT,
            collector_python=Path(sys.executable),
        )

    def start_attempt(self) -> None:
        with closing(connect(self.database)) as ledger:
            row = claim(ledger, 10000, incident_id=RUN)
            assert row is not None
            self.claim_token = row["claim_token"]

    def finish_attempt(self, error: str | None = None) -> None:
        with closing(connect(self.database)) as ledger:
            finish(
                ledger,
                RUN,
                claim_token=self.claim_token,
                finding=self.report if error is None else None,
                error=error,
                now=10000,
            )

    def test_launch_validates_independent_clis(self) -> None:
        execute = subprocess.run
        with closing(connect(self.database)) as ledger:
            with ledger:
                ledger.execute("DELETE FROM incidents")

        def collect(
            command: list[str],
            *,
            cwd: Path,
            capture_output: bool,
            text: bool,
            timeout: int,
        ) -> subprocess.CompletedProcess[str]:
            if command[2] == "collector.poll":
                result = execute(
                    [*command, "--validate-only"],
                    cwd=cwd,
                    capture_output=capture_output,
                    text=text,
                    timeout=min(timeout, 20),
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("Collection plan is valid", result.stderr)
            elif command[2] == "legacy_monitor.log_rules.cli":
                result = execute(
                    [*command, "--validate-only"],
                    cwd=cwd,
                    capture_output=capture_output,
                    text=text,
                    timeout=min(timeout, 20),
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                path = self.state / pool.FILENAME
                with closing(pool.connect(path)) as events, events:
                    pool.emit(events, [detected(event(), int(time.time()))])
            else:
                self.assertEqual(
                    command[2], "investigator.runtime.investigation_worker"
                )
                script = (
                    "from unittest.mock import patch\n"
                    "from investigator.runtime import "
                    "investigation_worker as worker\n"
                    "with patch.object(worker, 'investigate_next'):\n"
                    "    worker.main()\n"
                )
                result = execute(
                    [command[0], "-c", script, *command[3:]],
                    cwd=cwd,
                    capture_output=capture_output,
                    text=text,
                    timeout=min(timeout, 20),
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.start_attempt()
                self.finish_attempt()
            self.assertEqual(result.stdout, "")
            return result

        with patch.object(runner.subprocess, "run", side_effect=collect):
            result = self.run_case()

        self.assertEqual(result["status"], "complete")
        self.assertEqual(result["attempts"], 1)
        self.assertTrue(all(result["checks"].values()))

    def test_wait_covers_default_source_interval_without_extra_attempts(
        self,
    ) -> None:
        elapsed = 0.0

        def wait(seconds: float) -> None:
            nonlocal elapsed
            elapsed += seconds

        def collect(
            *_args: Any, **_kwargs: Any
        ) -> subprocess.CompletedProcess[str]:
            if elapsed >= 120:
                self.start_attempt()
                self.finish_attempt()

            return subprocess.CompletedProcess([], 0)

        with (
            patch.object(runner.subprocess, "run", side_effect=collect),
            patch.object(runner.time, "sleep", side_effect=wait),
        ):
            result = self.run_case()

        self.assertEqual(result["status"], "complete")
        self.assertEqual(result["attempts"], 1)
        self.assertGreaterEqual(elapsed, 120)

    def test_in_progress_attempt_finishes_before_scoring(self) -> None:
        def collect(
            *_args: Any, **_kwargs: Any
        ) -> subprocess.CompletedProcess[str]:
            self.start_attempt()
            return subprocess.CompletedProcess([], 0)

        def wait(_seconds: float) -> None:
            self.finish_attempt()

        with (
            patch.object(runner.subprocess, "run", side_effect=collect) as run,
            patch.object(
                runner.time,
                "sleep",
                side_effect=wait,
            ) as sleep,
        ):
            result = self.run_case()

        self.assertEqual(result["status"], "complete")
        self.assertTrue(all(result["checks"].values()))
        self.assertEqual(run.call_count, 1)
        self.assertEqual(sleep.call_count, 1)

    def test_failed_attempt_is_returned_without_retrying(self) -> None:
        def collect(
            *_args: Any, **_kwargs: Any
        ) -> subprocess.CompletedProcess[str]:
            self.start_attempt()
            self.finish_attempt(error="ValueError")
            return subprocess.CompletedProcess([], 0)

        with patch.object(
            runner.subprocess, "run", side_effect=collect
        ) as run:
            result = self.run_case()

        self.assertEqual(result["status"], "pending")
        self.assertEqual(result["attempts"], 1)
        self.assertEqual(result["checks"], {})
        run.assert_called_once()

    def test_existing_attempt_is_rejected_before_collector_launch(
        self,
    ) -> None:
        self.start_attempt()

        with patch.object(runner.subprocess, "run") as run:
            with self.assertRaisesRegex(RuntimeError, "already consumed"):
                self.run_case()

        run.assert_not_called()

    def test_unavailable_attempt_stops_with_budget_accounting_intact(
        self,
    ) -> None:
        with (
            patch.object(
                runner.subprocess,
                "run",
                return_value=subprocess.CompletedProcess([], 0),
            ) as run,
            patch.object(runner.time, "sleep"),
        ):
            with self.assertRaisesRegex(RuntimeError, "No completed attempt"):
                self.run_case()

        self.assertEqual(run.call_count, runner.MAX_POLLS)

        with closing(sqlite3.connect(self.database)) as ledger:
            self.assertEqual(
                ledger.execute("SELECT COUNT(*) FROM attempts").fetchone()[0],
                0,
            )

    def test_missing_ledger_is_not_created_by_read(self) -> None:
        missing = self.root / "missing"
        self.assertIsNone(runner.read_incident(missing, RUN))
        self.assertFalse(missing.exists())

    def test_cli_uses_current_host_paths_and_private_result_file(self) -> None:
        manifest = self.root / "cases.json"
        manifest.write_text(json.dumps({"cases": [self.case]}))
        completed = {"status": "complete", "checks": {"pass": True}}

        with (
            patch("sys.argv", ["run_live_cases", "--manifest", str(manifest)]),
            patch.object(runner, "run_case", return_value=completed) as run,
            redirect_stdout(io.StringIO()),
        ):
            runner.main()

        run.assert_called_once_with(
            self.case,
            config=Path("/etc/hermes-lab/executor.json"),
            collection_plan=Path("/etc/hermes-lab/collection.json"),
            log_rules=Path("/etc/hermes-lab/log-rules.json"),
            state=Path("/var/lib/hermes-lab-observations"),
            findings=Path("/srv/hermes-lab/findings"),
            code=Path("/srv/hermes-lab/code"),
            collector_python=runner.COLLECTOR_PYTHON,
        )
        output = self.root / "results.json"
        self.assertEqual(
            json.loads(output.read_text()), {"cases": [completed]}
        )
        self.assertEqual(output.stat().st_mode & 0o777, 0o600)
