import json
import subprocess
import tempfile
import unittest
from collections.abc import Callable
from pathlib import Path
from unittest.mock import Mock, patch

from aws_access.configuration import CredentialError
from investigator.runtime import local_config, local_host
from investigator.runtime.resource_configuration import configure_resources
from investigator.runtime.services import MONITOR_TIMERS
from observations.yaml import dump_yaml
from tests.test_aws_access import ACCOUNT, credentials, identity

RESOURCES = {
    "version": 1,
    "account_id": ACCOUNT,
    "region": "us-east-1",
    "bucket": "test-bucket",
    "log_group": "/test/logs",
    "notifications": {"enabled": False},
}


class LocalRuntimeTests(unittest.TestCase):
    def test_configure_uses_profile_and_local_resources_without_terraform(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "runtime.yaml"
            source.write_bytes(dump_yaml(RESOURCES))
            exported = root / "profile.json"
            exported.write_text(json.dumps(credentials()))
            destination = root / "configured"
            call = Mock(return_value=identity())
            with (
                patch.object(local_config, "run_aws", call),
                patch.object(
                    local_config.shutil, "which", return_value="/usr/bin/aws"
                ),
            ):
                local_config.configure("chosen", source, destination, exported)
            compiled = json.loads(
                (destination / "investigator.json").read_bytes()
            )
            self.assertEqual(compiled["authentication"]["source"], "file")
            self.assertEqual(
                compiled["authentication"]["principal_id"], "AIDADEVELOPER"
            )
            self.assertNotIn("role_arn", compiled)
            self.assertTrue(
                all(
                    "assume-role" not in item.args[0]
                    for item in call.call_args_list
                )
            )
            self.assertEqual(
                (destination / "aws-credentials.json").stat().st_mode & 0o777,
                0o600,
            )
            before = (destination / "aws-credentials.json").read_bytes()
            exported.write_text(json.dumps(credentials("new-key")))
            changed = Mock(return_value=identity("other", "AIDAOTHER"))
            with (
                patch.object(local_config, "run_aws", changed),
                patch.object(
                    local_config.shutil, "which", return_value="/usr/bin/aws"
                ),
            ):
                with self.assertRaisesRegex(
                    CredentialError, "unexpected_aws_identity"
                ):
                    local_config.refresh("chosen", destination, exported)
            self.assertEqual(
                (destination / "aws-credentials.json").read_bytes(), before
            )

    def test_unknown_resource_keys_fail_before_credentials_are_resolved(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "runtime.yaml"
            path.write_bytes(dump_yaml({**RESOURCES, "unrestricted": True}))
            with patch.object(local_config, "resolve_credentials") as resolve:
                with self.assertRaises(ValueError):
                    local_config.configure(
                        "chosen",
                        path,
                        Path(directory) / "output",
                        Path(directory) / "missing-profile.json",
                    )
                resolve.assert_not_called()

    def test_provider_failure_exposes_only_safe_diagnostics(self) -> None:
        response = Mock(
            returncode=1,
            stdout=b"",
            stderr=b"An error occurred (AccessDenied): provider-secret",
        )
        with patch.object(
            local_config.subprocess, "run", return_value=response
        ):
            with self.assertRaises(
                local_config.LocalConfigurationError
            ) as caught:
                local_config.run_aws(["aws", "sts", "assume-role"], {})
        self.assertIn("Optional AWS role assumption", str(caught.exception))
        self.assertNotIn("provider-secret", str(caught.exception))

    def test_unhealthy_service_is_not_hidden_by_active_services(self) -> None:
        with (
            patch.object(Path, "exists", return_value=True),
            patch.object(local_host, "hermes_enabled", return_value=True),
            patch.object(
                local_host.subprocess, "run", side_effect=self.states("failed")
            ),
        ):
            self.assertFalse(local_host.check_services())

    def states(
        self, last: str = "active"
    ) -> Callable[..., subprocess.CompletedProcess[str]]:
        """Report every requested unit active except for the last one."""

        def show(
            command: list[str], **_options: object
        ) -> subprocess.CompletedProcess[str]:
            self.units = command[4:]
            states = ["active"] * (len(self.units) - 1) + [last]
            return subprocess.CompletedProcess(command, 0, "\n".join(states))

        return show

    def test_monitoring_host_is_healthy_without_agent_services(self) -> None:
        for running, expected in (
            (False, ["hermes-local-host.service"]),
            (True, ["hermes-local-host.service", *MONITOR_TIMERS]),
        ):
            with (
                self.subTest(running=running),
                patch.object(Path, "exists", return_value=running),
                patch.object(local_host, "hermes_enabled", return_value=False),
                patch.object(
                    local_host.subprocess, "run", side_effect=self.states()
                ),
            ):
                self.assertTrue(local_host.check_services())
                self.assertEqual(self.units, expected)

    def test_local_resources_leave_hermes_off_unless_requested(self) -> None:
        configured = configure_resources(RESOURCES, "chosen")
        self.assertFalse(configured["hermes_enabled"])
        self.assertEqual(configured["tool_packages"], [])
        configured = configure_resources(
            {**RESOURCES, "hermes_enabled": True}, "chosen"
        )
        self.assertIn("hermes-lab-aws", configured["tool_packages"])

        with self.assertRaisesRegex(ValueError, "true or false"):
            configure_resources(
                {**RESOURCES, "hermes_enabled": "yes"}, "chosen"
            )

    def test_refresh_atomically_installs_private_host_credentials(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            inputs = root / "input"
            inputs.mkdir()
            (inputs / "aws-credentials.json").write_text(
                "temporary credentials"
            )
            destination = root / "credentials"
            with (
                patch.object(local_host, "INPUT", inputs),
                patch.object(local_host, "Path", return_value=destination),
                patch.object(local_host.os, "chown"),
            ):
                local_host.install_credentials()
            self.assertEqual(
                (destination / "aws.json").read_text(), "temporary credentials"
            )
            self.assertEqual(
                (destination / "aws.json").stat().st_mode & 0o777, 0o640
            )
            self.assertEqual(destination.stat().st_mode & 0o777, 0o750)


if __name__ == "__main__":
    unittest.main()
