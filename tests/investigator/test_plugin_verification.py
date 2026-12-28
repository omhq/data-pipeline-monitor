import json
import subprocess
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from investigator.runtime import verify_hermes_plugin


class PluginVerificationTests(unittest.TestCase):
    def test_timeout_revokes_context_and_removes_only_its_test_container(
        self,
    ) -> None:
        database = Mock()
        database.execute.return_value.fetchone.return_value = (
            json.dumps(
                {
                    "run_id": "a" * 24,
                    "attempt_id": "attempt-1",
                    "timestamp": "2026-10-21T12:00:00+00:00",
                }
            ),
        )
        token = "b" * 64

        with (
            patch.object(
                verify_hermes_plugin.sqlite3, "connect", return_value=database
            ),
            patch.object(
                Path,
                "read_text",
                return_value="nousresearch/hermes-agent@sha256:" + "a" * 64,
            ),
            patch.object(
                Path,
                "stat",
                return_value=SimpleNamespace(st_uid=994, st_gid=994),
            ),
            patch.object(
                verify_hermes_plugin,
                "call",
                side_effect=[{"ok": True, "context_id": token}, {"ok": True}],
            ) as control,
            patch.object(
                verify_hermes_plugin.subprocess,
                "run",
                side_effect=[
                    subprocess.TimeoutExpired("docker", 180),
                    Mock(returncode=0),
                ],
            ) as run,
        ):
            with self.assertRaises(subprocess.TimeoutExpired):
                verify_hermes_plugin.verify(Path("/test-release"))

        docker = run.call_args_list[0].args[0]
        name = docker[docker.index("--name") + 1]

        self.assertTrue(name.startswith("hermes-lab-plugin-check-"))
        self.assertEqual(
            run.call_args_list[1].args[0], ["docker", "rm", "--force", name]
        )
        self.assertEqual(
            control.call_args_list[-1].args[1],
            {"operation": "close", "context_id": token},
        )
        self.assertIn("none", docker)
        self.assertFalse(any("control.sock" in value for value in docker))
        self.assertFalse(any(token in value for value in docker))


if __name__ == "__main__":
    unittest.main()
