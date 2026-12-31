import re
from abc import ABC, abstractmethod
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any, ClassVar, Protocol

from aws_access.configuration import AccessPolicy, CredentialError
from collector.execution import CollectionError, Deadline
from collector.providers.aws.client import AwsClient
from collector.providers.aws.identity import AwsIdentity
from collector.providers.aws.process import run_json
from observations.configuration import (
    InvalidConfiguration,
    fields,
    name,
    within,
)
from observations.yaml import load_yaml

from .errors import NodeError, TooMuch
from .settings import (
    Setting,
    anything_named,
    read_settings,
    text,
    texts,
)

MAX_RESPONSE_BYTES = 16 * 1024 * 1024
FROM_A_FILE = re.compile(r"(^|=)fileb?://")


def folders(value: object) -> tuple[str, ...]:
    listed = texts(value)

    # Without the last slash, my-bucket/out would allow my-bucket/outbox.
    if not all(
        item.endswith("/") and not item.startswith("/") for item in listed
    ):
        raise InvalidConfiguration("Write a folder as my-bucket/output/")

    return listed


class Connection(ABC):
    """Access that a person has approved, and what it may be used for.

    Definitions only name a connection. They can't change one, see a secret,
    or reach anything that it does not list. This keeps an AI that writes
    definitions inside the access that it was given.
    """

    kind: ClassVar[str]
    settings: ClassVar[tuple[Setting, ...]]

    def __init__(self, settings: Mapping[str, Any]) -> None:
        self.setting = settings

    @abstractmethod
    def allows(self) -> dict[str, Any]:
        """Say what can be reached, leaving out anything secret."""


class Aws(Connection):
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
    )

    def __init__(self, settings: Mapping[str, Any]) -> None:
        super().__init__(settings)

        try:
            AccessPolicy.load(dict(settings))
        except CredentialError:
            raise InvalidConfiguration(
                "Check account_id, region, and authentication"
            ) from None

        self.client = AwsClient(AwsIdentity.load(dict(settings)), run_large)

    def allows(self) -> dict[str, Any]:
        return {
            "log_groups": list(self.setting["log_groups"]),
            "folders": list(self.setting["folders"]),
        }

    def call(
        self,
        service: str,
        operation: str,
        arguments: list[str],
        deadline: Deadline,
    ) -> dict[str, Any]:
        # The AWS CLI would replace such a value with a file of our own.
        if any(FROM_A_FILE.search(item) for item in arguments):
            raise NodeError("unsupported_name", "A name can't be a file://")

        try:
            return self.client.call(service, operation, arguments, deadline)
        except CollectionError as error:
            if error.code == "credentials_expired":
                # Sign in again on the next read.
                self.client.environment = None
            if error.code == "upstream_response_too_large":
                raise TooMuch(error.code) from None

            raise NodeError(error.code) from None


def run_large(
    command: list[str], environment: dict[str, str], deadline: Deadline
) -> dict[str, Any]:
    return run_json(command, environment, deadline, MAX_RESPONSE_BYTES)


class Database(Protocol):
    """Anything that can answer a query. Rows are read by column name."""

    def query(
        self, statement: str, values: list[str], deadline: Deadline
    ) -> Iterator[dict[str, Any]]: ...


class DatabaseConnection(Connection):
    """A database. Give it a login that can only read."""

    kind = "database"

    @abstractmethod
    def database(self) -> Database: ...


class Code(Connection):
    """A folder of Python files that may be run."""

    kind = "code"
    settings = (
        Setting(
            "folder", "The folder that holds the files.", text, "/config/code"
        ),
    )

    def files(self) -> dict[str, Path]:
        folder = Path(self.setting["folder"])
        return {path.stem: path for path in sorted(folder.glob("*.py"))}

    def allows(self) -> dict[str, Any]:
        return {"files": list(self.files())}


class Connections:
    """Every approved connection, by name."""

    def __init__(self, connections: Mapping[str, Connection]) -> None:
        self.connections = connections

    @classmethod
    def parse(
        cls, value: object, kinds: Mapping[str, type[Connection]]
    ) -> Connections:
        raw = fields(value, {"version", "connections"})

        if type(raw["version"]) is not int or raw["version"] != 1:
            raise InvalidConfiguration("Use version: 1")

        connections = {}

        for identifier, item in anything_named(raw["connections"]).items():
            with within(f"connections.{name(identifier)}"):
                own = dict(anything_named(item))
                kind = own.pop("kind", None)

                if type(kind) is not str or kind not in kinds:
                    raise InvalidConfiguration(
                        f"kind is one of {', '.join(kinds)}"
                    )

                connection = kinds[kind]
                connections[identifier] = connection(
                    read_settings(connection.settings, own)
                )

        return cls(connections)

    @classmethod
    def load(
        cls, path: Path, kinds: Mapping[str, type[Connection]]
    ) -> Connections:
        return cls.parse(load_yaml(path), kinds)

    def get(self, identifier: object, wanted: type[Connection]) -> Connection:
        found = (
            self.connections.get(identifier)
            if type(identifier) is str
            else None
        )

        if not isinstance(found, wanted):
            fitting = [
                key
                for key, item in self.connections.items()
                if isinstance(item, wanted)
            ]
            raise InvalidConfiguration(
                f"connection must name one of kind {wanted.kind}. "
                f"Available: {', '.join(fitting) or 'none'}"
            )

        return found

    def describe(self) -> dict[str, Any]:
        return {
            key: {"kind": item.kind, **item.allows()}
            for key, item in self.connections.items()
        }
