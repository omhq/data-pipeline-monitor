import json
import os
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

from aws_access.configuration import AccessPolicy, CredentialError
from aws_access.provider import CredentialProvider

ACCOUNT = "111111111111"


def credentials(access_key: str = "source-key") -> dict[str, Any]:
    return {
        "Version": 1,
        "AccessKeyId": access_key,
        "SecretAccessKey": "host-only-secret",
    }


def identity(
    name: str = "developer", identifier: str = "AIDADEVELOPER"
) -> dict[str, str]:
    return {
        "Account": ACCOUNT,
        "Arn": f"arn:aws:iam::{ACCOUNT}:user/{name}",
        "UserId": identifier,
    }


def policy(**authentication: object) -> AccessPolicy:
    return AccessPolicy.load(
        {
            "account_id": ACCOUNT,
            "region": "us-east-1",
            "authentication": authentication,
        }
    )


class CredentialProviderTests(unittest.TestCase):
    def test_exported_profile_checks_identity_using_only_frozen_credentials(
        self,
    ) -> None:
        provider = CredentialProvider(
            policy(source="profile", profile="chosen")
        )
        call = Mock(return_value=identity())
        acquired = provider.authenticate_exported(credentials(), call)
        self.assertEqual(acquired.principal.identifier, "AIDADEVELOPER")
        call.assert_called_once()
        command, environment = call.call_args.args
        self.assertEqual(command[1:3], ["sts", "get-caller-identity"])
        self.assertEqual(environment["AWS_ACCESS_KEY_ID"], "source-key")
        self.assertEqual(environment["AWS_CONFIG_FILE"], "/dev/null")
        self.assertEqual(
            environment["AWS_SHARED_CREDENTIALS_FILE"], "/dev/null"
        )
        self.assertNotIn("AWS_PROFILE", environment)
        with self.assertRaisesRegex(
            CredentialError, "unexpected_aws_identity"
        ):
            provider.authenticate_exported(
                credentials(),
                Mock(return_value=identity("other", "AIDAOTHER")),
            )

    def test_exported_profile_rejects_wrong_account_before_role_assumption(
        self,
    ) -> None:
        call = Mock(return_value={**identity(), "Account": "222222222222"})
        provider = CredentialProvider(
            policy(
                source="profile",
                profile="chosen",
                assume_role_arn=f"arn:aws:iam::{ACCOUNT}:role/evidence",
            )
        )
        with self.assertRaisesRegex(
            CredentialError, "unexpected_aws_identity"
        ):
            provider.authenticate_exported(credentials(), call)
        call.assert_called_once()

    def test_exported_profile_cannot_replace_a_file_or_instance_source(
        self,
    ) -> None:
        for settings in (
            policy(source="instance"),
            policy(
                source="file",
                path="/private/credentials.json",
                principal_id="AIDADEVELOPER",
            ),
        ):
            with self.subTest(source=settings.source):
                call = Mock()
                with self.assertRaisesRegex(
                    CredentialError, "invalid_configuration"
                ):
                    CredentialProvider(settings).authenticate_exported(
                        credentials(), call
                    )
                call.assert_not_called()

    def test_profile_uses_credentials_directly_without_assuming_a_role(
        self,
    ) -> None:
        provider = CredentialProvider(
            policy(source="profile", profile="chosen")
        )
        call = Mock(side_effect=[credentials(), identity()])
        acquired = provider.authenticate(call)
        self.assertEqual(acquired.principal.identifier, "AIDADEVELOPER")
        self.assertEqual(
            acquired.environment["AWS_ACCESS_KEY_ID"], "source-key"
        )
        self.assertNotIn("AWS_PROFILE", acquired.environment)
        self.assertNotIn("AWS_SESSION_TOKEN", acquired.environment)
        self.assertTrue(
            all(
                "assume-role" not in entry.args[0]
                for entry in call.call_args_list
            )
        )
        self.assertEqual(
            call.call_args_list[0].args[1]["AWS_PROFILE"], "chosen"
        )
        self.assertNotIn("host-only-secret", repr(acquired))

    def test_explicit_sources_ignore_ambient_keys_and_endpoint_overrides(
        self,
    ) -> None:
        with patch.dict(
            os.environ,
            {
                "AWS_PROFILE": "wrong",
                "AWS_ACCESS_KEY_ID": "wrong-key",
                "AWS_ENDPOINT_URL": "http://wrong",
                "HTTPS_PROXY": "http://wrong",
            },
        ):
            for source in (
                policy(source="instance"),
                policy(source="profile", profile="chosen"),
            ):
                environment = source.environment()
                for field in (
                    "AWS_ACCESS_KEY_ID",
                    "AWS_ENDPOINT_URL",
                    "HTTPS_PROXY",
                ):
                    self.assertNotIn(field, environment)
            self.assertEqual(source.environment()["AWS_PROFILE"], "chosen")

    def test_wrong_account_stops_before_any_role_or_service_call(self) -> None:
        call = Mock(
            side_effect=[
                credentials(),
                {**identity(), "Account": "222222222222"},
            ]
        )
        with self.assertRaisesRegex(
            CredentialError, "unexpected_aws_identity"
        ):
            CredentialProvider(
                policy(source="profile", profile="chosen")
            ).authenticate(call)
        self.assertEqual(call.call_count, 2)

    def test_optional_role_assumption_checks_both_principals(self) -> None:
        role = f"arn:aws:iam::{ACCOUNT}:role/evidence"
        temporary = {
            **credentials("role-key"),
            "SessionToken": "role-token",
            "Expiration": (
                datetime.now(UTC) + timedelta(minutes=15)
            ).isoformat(),
        }
        call = Mock(
            side_effect=[
                credentials(),
                identity(),
                {"Credentials": temporary},
                {
                    "Account": ACCOUNT,
                    "Arn": (
                        f"arn:aws:sts::{ACCOUNT}:assumed-role/evidence/session"
                    ),
                    "UserId": "AROEVIDENCE:session",
                },
            ]
        )
        acquired = CredentialProvider(
            policy(source="profile", profile="chosen", assume_role_arn=role)
        ).authenticate(call)
        self.assertEqual(acquired.environment["AWS_ACCESS_KEY_ID"], "role-key")
        self.assertEqual(acquired.source_principal.identifier, "AIDADEVELOPER")
        self.assertEqual(acquired.principal.identifier, "AROEVIDENCE")
        self.assertIn(role, call.call_args_list[2].args[0])

    def test_file_refresh_cannot_change_an_active_snapshot_or_principal(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "credentials.json"
            path.write_text(json.dumps(credentials()))
            provider = CredentialProvider(
                policy(
                    source="file", path=str(path), principal_id="AIDADEVELOPER"
                )
            )
            first = provider.authenticate(Mock(return_value=identity()))
            path.write_text(json.dumps(credentials("refreshed-key")))
            second = provider.authenticate(Mock(return_value=identity()))
            self.assertEqual(
                first.environment["AWS_ACCESS_KEY_ID"], "source-key"
            )
            self.assertEqual(
                second.environment["AWS_ACCESS_KEY_ID"], "refreshed-key"
            )
            with self.assertRaisesRegex(
                CredentialError, "unexpected_aws_identity"
            ):
                provider.authenticate(
                    Mock(return_value=identity("other", "AIDAOTHER"))
                )

    def test_expired_or_missing_file_never_falls_back_to_host_credentials(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "credentials.json"
            provider = CredentialProvider(
                policy(
                    source="file", path=str(path), principal_id="AIDADEVELOPER"
                )
            )
            call = Mock()
            with self.assertRaisesRegex(
                CredentialError, "credentials_unavailable"
            ):
                provider.authenticate(call)
            path.write_text(
                json.dumps(
                    {**credentials(), "Expiration": "2000-01-01T00:00:00Z"}
                )
            )
            with self.assertRaisesRegex(
                CredentialError, "credentials_expired"
            ):
                provider.authenticate(call)
            call.assert_not_called()

    def test_unknown_or_implicit_authentication_is_rejected(self) -> None:
        for settings in (
            {},
            {"source": "profile", "profile": "default"},
            {"source": "instance", "profile": "hidden"},
            {"source": "profile", "profile": "chosen", "command": "override"},
        ):
            with self.subTest(settings=settings):
                with self.assertRaises(CredentialError):
                    policy(**settings)
