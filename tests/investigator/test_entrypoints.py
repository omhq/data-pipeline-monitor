import io
import subprocess
import sys
import tarfile
import unittest
from unittest.mock import Mock, patch

from investigator.runtime import (
    containers,
    deploy,
    deploy_executor,
    deploy_plugin,
    recovery,
)


class EntrypointTests(unittest.TestCase):
    def test_evaluation_runner_loads_without_site_packages(self) -> None:
        result = subprocess.run(
            [
                sys.executable,
                "-E",
                "-S",
                "-m",
                "evals.run_live_cases",
                "--help",
            ],
            cwd=deploy.PROJECT_ROOT,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--manifest", result.stdout)

    def test_image_python_probe_is_isolated_and_rejects_an_older_runtime(
        self,
    ) -> None:
        image = "nousresearch/hermes-agent@sha256:" + "a" * 64

        with patch.object(containers.subprocess, "run") as run:
            run.return_value.returncode = 0
            containers.verify_image_python(image)
            command = run.call_args.args[0]

            self.assertEqual(run.call_args.kwargs["timeout"], 30)
            self.assertEqual(command[command.index("--network") + 1], "none")
            self.assertEqual(command[command.index("--pull") + 1], "never")
            self.assertNotIn("--mount", command)
            self.assertNotIn("-v", command)
            self.assertEqual(
                command[command.index("--entrypoint") + 1],
                "/opt/hermes/.venv/bin/python",
            )
            run.return_value.returncode = 1

            with self.assertRaisesRegex(ValueError, "Python 3.14"):
                containers.verify_image_python(image)

    def test_plugin_archive_excludes_host_aws_execution(
        self,
    ) -> None:
        with tarfile.open(
            fileobj=io.BytesIO(deploy_plugin.build_archive()), mode="r:gz"
        ) as archive:
            names = set(archive.getnames())

        for package in (
            "hermes_lab_aws",
            "aws_cloudwatch",
            "aws_cloudtrail",
            "aws_sqs",
            "aws_lambda",
        ):
            for filename in (
                "__init__.py",
                "client.py",
                "tools.py",
                "schemas.py",
                "plugin.yaml",
            ):
                self.assertIn(
                    f"investigator/tools/{package}/{filename}", names
                )

        self.assertIn("investigator/runtime/verify_plugin_image.py", names)
        self.assertIn("tool_boundary/wire.py", names)
        self.assertIn(
            "investigator/capabilities/pipeline_health/tools/plugin.yaml",
            names,
        )
        self.assertNotIn(
            "investigator/capabilities/pipeline_health/extension.py", names
        )
        self.assertNotIn("tool_boundary/providers/aws.py", names)
        self.assertNotIn("incidents/database.py", names)
        self.assertTrue(all(".local" not in name for name in names))

    def test_host_archives_include_package_selection(self) -> None:
        for builder in (deploy.build_archive, deploy_executor.build_archive):
            with (
                self.subTest(builder=builder.__module__),
                tarfile.open(
                    fileobj=io.BytesIO(builder()), mode="r:gz"
                ) as archive,
            ):
                names = archive.getnames()
                self.assertIn("tool_boundary/catalog.py", names)
                self.assertIn("tool_boundary/services/s3.py", names)
                self.assertIn("tool_boundary/providers/aws.py", names)
                self.assertIn("tool_boundary/registered.py", names)
                self.assertIn("observations/configurations/base.py", names)
                self.assertIn("observations/configurations/registry.py", names)
                self.assertIn("investigator/capabilities/__init__.py", names)
                self.assertIn(
                    "investigator/capabilities/pipeline_health/server.py",
                    names,
                )
                self.assertFalse(
                    any(name.startswith("capabilities/") for name in names)
                )

    def test_runtime_archive_contains_independent_host_packages(self) -> None:
        with tarfile.open(
            fileobj=io.BytesIO(deploy.build_archive()), mode="r:gz"
        ) as archive:
            names = set(archive.getnames())

        for name in (
            "collector/poll.py",
            "collector/configure.py",
            "collector/requirements.txt",
            "incidents/database.py",
            "incidents/queue.py",
            "collector/registered.py",
            "collector/connectors/base.py",
            "collector/connectors/cloudwatch.py",
            "collector/connectors/cloudtrail.py",
            "collector/providers/aws/client.py",
            "investigator/runtime/notification_aws.py",
            "investigator/runtime/reports.py",
            "monitor/templates/observations.yaml",
            "monitor/templates/pipeline-health.yaml",
            "investigator/capabilities/pipeline_health/skills/"
            "investigate_pipeline_health/SKILL.md",
        ):
            self.assertIn(name, names)

        self.assertFalse(
            any(
                name.startswith(
                    ("investigator/collector/", "investigator/incidents/")
                )
                for name in names
            )
        )

    def test_container_builders_preserve_evidence_and_credential_boundaries(
        self,
    ) -> None:
        config = {
            "hermes_image": "nousresearch/hermes-agent@sha256:" + "a" * 64,
            "tools_image": "sha256:" + "b" * 64,
        }

        tools = containers.tools_arguments(config)
        model = containers.runtime_arguments(config)

        self.assertIn("--read-only", tools)
        self.assertIn("/srv/hermes-lab/evidence:/evidence:ro", tools)
        self.assertNotIn("/srv/hermes-lab/hermes:/opt/data", tools)
        self.assertIn("hermes-lab-tools-net", tools)
        self.assertIn("hermes-lab-runtime-net", model)
        self.assertTrue(
            all("docker.sock" not in value for value in tools + model)
        )
        self.assertIn(
            "/run/hermes-lab-executor/requests:/run/hermes-lab-aws:ro", model
        )
        self.assertFalse(
            any("hermes-lab-executor" in value for value in tools)
        )
        self.assertFalse(any("control.sock" in value for value in model))
        self.assertFalse(any("PYTHONPATH=" in value for value in model))
        self.assertIn(
            "/srv/hermes-lab/code/tool_boundary/selection.py:"
            "/opt/hermes-lab/tool_boundary/selection.py:ro",
            model,
        )

        self.assertIn(
            "/srv/hermes-lab/ops/tool-packages.json:/opt/hermes-lab/tool-packages.json:ro",
            model,
        )
        self.assertFalse(
            any(
                "/tool_boundary/services" in value
                or "/tool_boundary/policy.py" in value
                or "/tool_boundary/catalog.py" in value
                for value in model
            )
        )

        with self.assertRaises(ValueError):
            containers.runtime_arguments({"hermes_image": "hermes:latest"})

    def test_restore_rejects_other_accounts_before_starting_any_restore(
        self,
    ) -> None:
        request = Mock(
            return_value={
                "ResourceType": "EBS",
                "ResourceArn": (
                    "arn:aws:ec2:us-east-1:999999999999:volume/vol-test"
                ),
            }
        )
        config = {
            "account_id": "111111111111",
            "region": "us-east-1",
            "backup_vault": "lab-vault",
        }

        with self.assertRaises(SystemExit):
            recovery.restore_volume(request, config, "recovery-point")

        request.assert_called_once_with(
            "backup",
            "describe-recovery-point",
            "--backup-vault-name",
            "lab-vault",
            "--recovery-point-arn",
            "recovery-point",
        )


if __name__ == "__main__":
    unittest.main()
