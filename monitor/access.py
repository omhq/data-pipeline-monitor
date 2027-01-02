import re
from dataclasses import dataclass
from pathlib import Path

from collector.execution import Deadline
from connectors.approved import Approved
from connectors.aws import Aws
from observations.configuration import InvalidConfiguration, fields, within
from observations.yaml import load_yaml

from .connectors import SavedConnectors

FILENAME = "settings.yaml"
SEND_SECONDS = 40


@dataclass(frozen=True)
class Topic:
    """Where alerts go. Amazon SNS turns each one into an email."""

    approved: Approved
    name: object
    arn: str

    @property
    def connector(self) -> Aws:
        connector = self.approved.connector(self.name, Aws)
        region = connector.setting["region"]
        account = connector.setting["account_id"]

        if not self.arn.startswith(f"arn:aws:sns:{region}:{account}:"):
            raise InvalidConfiguration(
                "topic_arn must be an SNS topic in the connector's account "
                "and region"
            )

        return connector

    def publish(self, subject: str, message: str) -> None:
        self.connector.request(
            "sns",
            "publish",
            {"TopicArn": self.arn, "Subject": subject, "Message": message},
            Deadline(SEND_SECONDS),
        )


@dataclass(frozen=True)
class Heartbeat:
    """How AWS knows that the monitor is alive and well."""

    approved: Approved
    connector_name: object
    name: str

    @property
    def connector(self) -> Aws:
        return self.approved.connector(self.connector_name, Aws)


@dataclass(frozen=True)
class Access:
    """What a person has approved. The monitor can never change it.

    Connectors can change while it runs, so each use looks them up again.
    """

    approved: Approved
    topic: Topic | None = None
    heartbeat: Heartbeat | None = None

    def problem(self) -> str | None:
        """Say why alerts or the heartbeat can't use their connector."""
        try:
            if self.topic is not None:
                with within("alerts"):
                    _ = self.topic.connector

            if self.heartbeat is not None:
                with within("heartbeat"):
                    _ = self.heartbeat.connector
        except InvalidConfiguration as error:
            return str(error)

        return None

    def uses(self, identifier: str) -> bool:
        return (self.topic is not None and self.topic.name == identifier) or (
            self.heartbeat is not None
            and self.heartbeat.connector_name == identifier
        )


def parse_topic(value: object, approved: Approved) -> Topic:
    raw = fields(value, {"connector", "topic_arn"})
    arn = raw["topic_arn"]

    if type(arn) is not str or not re.fullmatch(
        r"arn:aws:sns:[a-z0-9-]+:[0-9]{12}:[A-Za-z0-9_-]{1,256}", arn
    ):
        raise InvalidConfiguration("topic_arn must be an SNS topic")

    return Topic(approved, raw["connector"], arn)


def parse_heartbeat(value: object, approved: Approved) -> Heartbeat:
    raw = fields(value, {"connector", "name"})
    name = raw["name"]

    if type(name) is not str or not re.fullmatch(
        r"[a-z][a-z0-9-]{2,39}", name
    ):
        raise InvalidConfiguration("name needs 3 to 40 of a-z, 0-9, and -")

    return Heartbeat(approved, raw["connector"], name)


def load_access(configuration: Path, directory: Path) -> Access:
    """Join the saved connectors with settings.yaml, which is optional."""
    approved = Approved(SavedConnectors(directory))
    path = configuration / FILENAME

    if not path.is_file():
        return Access(approved)

    with within(FILENAME):
        raw = fields(
            load_yaml(path), {"version"}, {"python", "alerts", "heartbeat"}
        )

        if type(raw["version"]) is not int or raw["version"] != 1:
            raise InvalidConfiguration("Use version: 1")

        if type(raw.get("python", False)) is not bool:
            raise InvalidConfiguration("python is true or false")

        approved.python = raw.get("python", False)
        topic = heartbeat = None

        if "alerts" in raw:
            with within("alerts"):
                topic = parse_topic(raw["alerts"], approved)

        if "heartbeat" in raw:
            with within("heartbeat"):
                heartbeat = parse_heartbeat(raw["heartbeat"], approved)

        return Access(approved, topic, heartbeat)
