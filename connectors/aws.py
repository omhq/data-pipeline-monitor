import re
from collections.abc import Mapping
from typing import Any

from aws_access.configuration import AccessPolicy, CredentialError
from collector.execution import CollectionError, Deadline
from collector.providers.aws.client import AwsClient
from collector.providers.aws.identity import AwsIdentity
from collector.providers.aws.process import run_json
from observations.configuration import InvalidConfiguration
from observations.settings import Setting, anything_named, text, texts

from .aws_session import AwsSession, sign_in_with
from .command_line import CommandLine, split_command
from .errors import ReadError, TooMuch

MAX_RESPONSE_BYTES = 16 * 1024 * 1024
FROM_A_FILE = re.compile(r"(^|=)fileb?://")
READS = re.compile(
    r"[a-z0-9-]+ ((get|list|describe|lookup|filter|head)-[a-z0-9-]+"
    r"|query|scan)"
)
# These answer with something that must stay secret.
SECRET = re.compile(r"^(sts|ssm|sso) |secret|credential|password|token")
# The connector decides who signs in, where, and how the answer looks.
OWN_OPTIONS = (
    "--ca-bundle",
    "--debug",
    "--endpoint-url",
    "--generate-cli-skeleton",
    "--no-paginate",
    "--no-sign-request",
    "--no-verify-ssl",
    "--output",
    "--profile",
    "--query",
    "--region",
)
MORE_PAGES = (
    "NextToken",
    "nextToken",
    "NextMarker",
    "NextContinuationToken",
    "LastEvaluatedKey",
)


def folders(value: object) -> tuple[str, ...]:
    listed = texts(value)

    # Without the last slash, my-bucket/out would allow my-bucket/outbox.
    if not all(
        item.endswith("/") and not item.startswith("/") for item in listed
    ):
        raise InvalidConfiguration("Write a folder as my-bucket/output/")

    return listed


def commands(value: object) -> tuple[str, ...]:
    listed = texts(value)

    for item in listed:
        if not READS.fullmatch(item):
            raise InvalidConfiguration(
                f"{item} must be a service and an operation that only reads, "
                "such as sqs get-queue-attributes"
            )
        if SECRET.search(item):
            raise InvalidConfiguration(f"{item} can return secrets")

    return listed


class Aws(CommandLine):
    """One AWS account and region."""

    kind = "aws"
    settings = (
        Setting("account_id", "The AWS account.", text, "111111111111"),
        Setting("region", "The AWS region.", text, "us-east-1"),
        Setting(
            "authentication",
            "Where the credentials come from.",
            anything_named,
            {"source": "profile", "profile": "my-profile"},
        ),
        Setting(
            "log_groups", "Log groups that may be read.", texts, ["/app"], ()
        ),
        Setting(
            "folders",
            "S3 folders that may be read, starting with the bucket.",
            folders,
            ["my-bucket/output/"],
            (),
        ),
        Setting(
            "commands",
            "AWS CLI commands that may be run, with any options. Only ones "
            "that read. Each can reach whatever this login can.",
            commands,
            ["cloudwatch get-metric-statistics"],
            (),
        ),
    )

    def __init__(self, settings: Mapping[str, Any]) -> None:
        super().__init__(settings)

        try:
            AccessPolicy.load(dict(settings))
        except CredentialError:
            raise InvalidConfiguration(
                "Check account_id, region, and authentication"
            ) from None

        identity = AwsIdentity.load(dict(settings))
        self.session = AwsSession(identity.region, sign_in_with(identity))
        # Only for commands that a person writes as AWS CLI text.
        self.client = AwsClient(identity, run_large)

    def allows(self) -> dict[str, Any]:
        return {
            "log_groups": list(self.setting["log_groups"]),
            "folders": list(self.setting["folders"]),
            "commands": list(self.setting["commands"]),
        }

    def check_command(self, text: str) -> None:
        self.parts(text)

    def parts(self, text: str) -> tuple[str, str, list[str]]:
        words, options = split_command(text)

        if words[:1] == ["aws"]:
            words = words[1:]

        allowed = self.setting["commands"]

        if " ".join(words) not in allowed:
            raise InvalidConfiguration(
                "This connector allows these commands: "
                f"{', '.join(allowed) or 'none'}"
            )

        for option in options:
            given = option.partition("=")[0]

            # The AWS CLI also accepts the start of an option's name.
            if given.startswith("--cli-") or any(
                own.startswith(given) for own in OWN_OPTIONS
            ):
                raise InvalidConfiguration(f"Leave out {given}")

        service, operation = words
        return service, operation, options

    def command(self, text: str, deadline: Deadline) -> Mapping[str, Any]:
        answer = self.run(*self.parts(text), deadline)

        # Half an answer must never pass for all of it.
        if answer.get("IsTruncated") or any(map(answer.get, MORE_PAGES)):
            raise TooMuch("more_pages", "Ask for less, so it fits one page")

        return answer

    def request(
        self,
        service: str,
        operation: str,
        parameters: dict[str, Any],
        deadline: Deadline,
    ) -> dict[str, Any]:
        """Ask AWS directly. Readers check first that it is approved."""
        return self.session.request(service, operation, parameters, deadline)

    def read_file(
        self, bucket: str, key: str, etag: str, deadline: Deadline
    ) -> bytes:
        return self.session.read_file(bucket, key, etag, deadline)

    def run(
        self,
        service: str,
        operation: str,
        arguments: list[str],
        deadline: Deadline,
    ) -> dict[str, Any]:
        # The AWS CLI would replace such a value with a file of our own.
        if any(FROM_A_FILE.search(item) for item in arguments):
            raise ReadError("unsupported_name", "A name can't be a file://")

        try:
            return self.client.call(service, operation, arguments, deadline)
        except CollectionError as error:
            if error.code == "credentials_expired":
                # Sign in again on the next read.
                self.client.environment = None
            if error.code == "upstream_response_too_large":
                raise TooMuch(error.code) from None

            raise ReadError(error.code) from None


def run_large(
    command: list[str], environment: dict[str, str], deadline: Deadline
) -> dict[str, Any]:
    return run_json(command, environment, deadline, MAX_RESPONSE_BYTES)
