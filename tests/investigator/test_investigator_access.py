import json
import subprocess
import unittest
from unittest.mock import Mock, patch

from investigator.runtime.iam_policy_checks import policy_cases
from investigator.runtime.verify_investigator_access import (
    AwsFailure,
    aws_request,
    denied_read,
    host_environment,
    verify_identity,
)


class InvestigatorAccessTests(unittest.TestCase):
    def setUp(self) -> None:
        self.config = {
            "tool_packages": ["hermes-lab-aws", "hermes-cloudwatch"],
            "cloudtrail_resource_names": [],
            "account_id": "123456789012",
            "region": "us-east-1",
            "bucket": "test-lab-bucket",
            "role_arn": "arn:aws:iam::123456789012:role/test-investigator",
            "log_group": "/aws/lambda/test-loader",
            "log_group_arn": (
                "arn:aws:logs:us-east-1:123456789012:"
                "log-group:/aws/lambda/test-loader"
            ),
        }

    def test_denial_requires_access_denied_and_rejects_unexpected_success(
        self,
    ) -> None:
        request = Mock(return_value={})

        with self.assertRaisesRegex(ValueError, "Unexpectedly allowed"):
            denied_read(request, "s3api", "list-buckets")

        request.side_effect = AwsFailure(
            "s3api", "list-buckets", "An error occurred (AccessDenied)"
        )

        self.assertTrue(
            denied_read(request, "s3api", "list-buckets")["passed"]
        )

        request.side_effect = AwsFailure(
            "s3api", "get-object", "An error occurred (NoSuchKey)"
        )

        with self.assertRaisesRegex(ValueError, "Expected AccessDenied"):
            denied_read(request, "s3api", "get-object")

    def test_simulation_covers_writes_but_never_expects_them_to_be_allowed(
        self,
    ) -> None:
        cases = list(policy_cases(self.config))
        decisions = {action: allowed for action, _, _, allowed in cases}

        for action in (
            "s3:PutObject",
            "s3:DeleteObject",
            "s3:PutBucketPolicy",
            "logs:PutLogEvents",
            "logs:DeleteLogGroup",
            "logs:Unmask",
            "cloudwatch:PutMetricData",
            "iam:PassRole",
            "sts:AssumeRole",
        ):
            self.assertFalse(decisions[action])

    def test_host_credentials_cannot_fall_back_to_operator_environment(
        self,
    ) -> None:
        with patch.dict(
            "os.environ",
            {
                "AWS_PROFILE": "operator",
                "AWS_ACCESS_KEY_ID": "test-access",
                "AWS_SECRET_ACCESS_KEY": "test-secret",
                "AWS_SESSION_TOKEN": "test-session",
            },
        ):
            environment = host_environment()

        for key in (
            "AWS_PROFILE",
            "AWS_ACCESS_KEY_ID",
            "AWS_SECRET_ACCESS_KEY",
            "AWS_SESSION_TOKEN",
        ):
            self.assertNotIn(key, environment)
        self.assertEqual(environment["AWS_CONFIG_FILE"], "/dev/null")
        self.assertEqual(
            environment["AWS_SHARED_CREDENTIALS_FILE"], "/dev/null"
        )

    def test_identity_requires_both_expected_account_and_role(self) -> None:
        role = self.config["role_arn"]
        identity = {
            "Account": "123456789012",
            "Arn": (
                "arn:aws:sts::123456789012:"
                "assumed-role/test-investigator/verification"
            ),
        }

        verify_identity(identity, self.config, role)

        with self.assertRaisesRegex(ValueError, "Wrong assumed role"):
            verify_identity(identity, self.config, role + "-other")

        identity["Account"] = "999999999999"

        with self.assertRaisesRegex(ValueError, "Wrong AWS account"):
            verify_identity(identity, self.config, role)

    def test_cli_failures_do_not_disclose_raw_authentication_output(
        self,
    ) -> None:
        response = subprocess.CompletedProcess(
            [], 1, "", "An error occurred (AccessDenied): sensitive-details"
        )

        with patch("subprocess.run", return_value=response):
            with self.assertRaises(AwsFailure) as result:
                aws_request(self.config, "s3api", "list-buckets")

        self.assertNotIn("sensitive-details", str(result.exception))
        self.assertIn("AccessDenied", str(result.exception))

        with patch(
            "subprocess.run",
            return_value=subprocess.CompletedProcess(
                [], 0, json.dumps({"Buckets": []}), ""
            ),
        ) as execute:
            aws_request(self.config, "s3api", "list-buckets")

        self.assertIsInstance(execute.call_args.args[0], list)
        self.assertNotIn("shell", execute.call_args.kwargs)


if __name__ == "__main__":
    unittest.main()
