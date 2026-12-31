import re
from dataclasses import dataclass
from pathlib import Path

from collector.execution import Deadline
from connectors.approved import Approved
from connectors.aws import Aws
from observations.configuration import InvalidConfiguration, fields, within
from observations.yaml import load_yaml

FILENAME = "access.yaml"
SEND_SECONDS = 40


@dataclass(frozen=True)
class Topic:
    """Where alerts go. Amazon SNS turns each one into an email."""

    connector: Aws
    arn: str

    def publish(self, subject: str, message: str) -> None:
        self.connector.call(
            "sns",
            "publish",
            [
                f"--topic-arn={self.arn}",
                f"--subject={subject}",
                f"--message={message}",
            ],
            Deadline(SEND_SECONDS),
        )


@dataclass(frozen=True)
class Heartbeat:
    """How AWS knows that the monitor is alive and well."""

    connector: Aws
    name: str


@dataclass(frozen=True)
class Access:
    """What a person has approved. The monitor can never change it."""

    approved: Approved
    topic: Topic | None = None
    heartbeat: Heartbeat | None = None


def parse_topic(value: object, approved: Approved) -> Topic:
    raw = fields(value, {"connector", "topic_arn"})
    connector = approved.connector(raw["connector"], Aws)
    region = connector.setting["region"]
    account = connector.setting["account_id"]
    arn = raw["topic_arn"]

    if type(arn) is not str or not re.fullmatch(
        rf"arn:aws:sns:{region}:{account}:[A-Za-z0-9_-]{{1,256}}", arn
    ):
        raise InvalidConfiguration(
            "topic_arn must be an SNS topic in the connector's account and "
            "region"
        )

    return Topic(connector, arn)


def parse_heartbeat(value: object, approved: Approved) -> Heartbeat:
    raw = fields(value, {"connector", "name"})
    name = raw["name"]

    if type(name) is not str or not re.fullmatch(
        r"[a-z][a-z0-9-]{2,39}", name
    ):
        raise InvalidConfiguration("name needs 3 to 40 of a-z, 0-9, and -")

    return Heartbeat(approved.connector(raw["connector"], Aws), name)


def load_access(directory: Path) -> Access:
    path = directory / FILENAME

    if not path.is_file():
        raise InvalidConfiguration(f"{FILENAME} is missing")

    with within(FILENAME):
        raw = fields(
            load_yaml(path),
            {"version", "connectors"},
            {"code", "alerts", "heartbeat"},
        )

        if type(raw["version"]) is not int or raw["version"] != 1:
            raise InvalidConfiguration("Use version: 1")

        approved = Approved.parse(raw["connectors"], raw.get("code"))
        topic = heartbeat = None

        if "alerts" in raw:
            with within("alerts"):
                topic = parse_topic(raw["alerts"], approved)

        if "heartbeat" in raw:
            with within("heartbeat"):
                heartbeat = parse_heartbeat(raw["heartbeat"], approved)

        return Access(approved, topic, heartbeat)
