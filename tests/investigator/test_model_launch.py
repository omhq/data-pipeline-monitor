import subprocess
import sys
import unittest
from unittest.mock import Mock, patch

import yaml

from investigator.runtime import chat_worker, launch, sessions
from tool_boundary.catalog import ToolPackages

from .test_executor import CONFIG


class ModelLaunchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.manifest_reader = patch.object(
            chat_worker,
            "read_package_manifest",
            return_value=ToolPackages.from_executor_config(CONFIG).manifest(),
        )
        self.manifest_reader.start()
        self.addCleanup(self.manifest_reader.stop)

    def test_chat_and_incidents_inherit_hermes_configuration(self) -> None:
        session_id = "a" * 32
        configuration_flags = {
            "--provider",
            "--model",
            "--reasoning",
            "--max-turns",
            "--run-budget",
        }

        for query, stream_json, incident in (
            (None, False, False),
            ("question", False, False),
            ("question", True, False),
            (None, False, True),
        ):
            with self.subTest(
                query=query, stream_json=stream_json, incident=incident
            ):
                with (
                    patch.object(
                        chat_worker, "import_module", return_value=yaml
                    ),
                    patch.object(
                        chat_worker, "run_command", return_value=7
                    ) as run,
                    patch.object(
                        chat_worker.Path,
                        "read_text",
                        return_value=(
                            "plugins:\n  enabled:\n"
                            "    - hermes-lab-aws\n    - hermes-cloudwatch\n"
                        ),
                    ),
                ):
                    result = chat_worker.launch(
                        session_id, 240, query, stream_json, incident
                    )

                self.assertEqual(result, 7)

                command, worker_session, seconds = run.call_args.args

                self.assertEqual(worker_session, session_id)
                self.assertEqual(seconds, 240)
                self.assertTrue(configuration_flags.isdisjoint(command))
                self.assertIn("--cli", command)
                self.assertEqual(
                    command[command.index("--toolsets") + 1],
                    "hermes_lab_aws,aws_cloudwatch",
                )
                self.assertEqual(
                    command[command.index("--in") + 1],
                    "/opt/hermes-lab/incident"
                    if incident
                    else "/opt/hermes-lab/chat",
                )
                self.assertEqual(
                    "--oneshot" in command, incident or query is not None
                )
                self.assertEqual(
                    "--format" in command, incident or stream_json
                )

                if incident:
                    self.assertNotIn("--query", command)
                    self.assertEqual(
                        command[command.index("--query-file") + 1], "-"
                    )
                elif query is not None:
                    self.assertEqual(
                        command[command.index("--query") + 1], query
                    )

    def child(self, code: str) -> subprocess.Popen[bytes]:
        process = subprocess.Popen(
            [sys.executable, "-c", code],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )

        stream = process.stdout

        if stream is None:
            self.stop_child(process)
            self.fail("Child output pipe is unavailable")

        self.addCleanup(stream.close)
        self.addCleanup(self.stop_child, process)

        return process

    def stop_child(self, process: subprocess.Popen[bytes]) -> None:
        if process.poll() is None:
            process.kill()

        process.wait(timeout=3)

    def test_successful_output_is_collected_and_session_is_checked(
        self,
    ) -> None:
        session = Mock()
        process = self.child("import sys\nsys.stdout.write('result\\n')")

        output = launch.collect_output(process, session, 2)

        self.assertEqual(output, "result\n")
        self.assertGreaterEqual(session.check.call_count, 1)

    def test_output_limit_failure_and_session_loss_are_errors(self) -> None:
        session = Mock()

        with patch.object(launch, "MAX_OUTPUT_BYTES", 16):
            with self.assertRaisesRegex(RuntimeError, "output limit"):
                launch.collect_output(
                    self.child("import sys\nsys.stdout.write('x' * 100)"),
                    session,
                    2,
                )

        with self.assertRaisesRegex(RuntimeError, "status 1"):
            launch.collect_output(
                self.child("raise SystemExit(1)"), session, 2
            )

        session.check.side_effect = sessions.SessionUnavailable("lost")

        with self.assertRaises(sessions.SessionUnavailable):
            launch.collect_output(
                self.child("import time; time.sleep(5)"), session, 2
            )

    def test_incident_launch_uses_same_worker_and_private_environment(
        self,
    ) -> None:
        session = Mock(session_id="a" * 32, token="b" * 64)

        command = launch.worker_command(session, 240, incident=True)

        self.assertIn("--incident", command)
        self.assertNotIn("-t", command)
        self.assertNotIn(session.token, command)
        self.assertNotIn("--query", command)
        self.assertEqual(
            launch.worker_environment(session)["HERMES_LAB_CONTEXT_ID"],
            session.token,
        )
