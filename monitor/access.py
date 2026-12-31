import re
from dataclasses import dataclass
from pathlib import Path

from collector.execution import Deadline
from nodes.connections import Aws, Connections
from nodes.registry import CONNECTIONS
from observations.configuration import InvalidConfiguration, fields, within
from observations.yaml import load_yaml

FILENAME = "access.yaml"
SEND_SECONDS = 40


@dataclass(frozen=True)
class Topic:
    """Where alerts go. Amazon SNS turns each one into an email."""

    connection: Aws
    arn: str

    def publish(self, subject: str, message: str) -> None:
        self.connection.call(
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

    connection: Aws
    name: str


@dataclass(frozen=True)
class Access:
    """What a person has approved. The monitor can never change it."""

    connections: Connections
    topic: Topic | None = None
    heartbeat: Heartbeat | None = None


def aws_connection(connections: Connections, name: object) -> Aws:
    found = connections.get(name, Aws)
    assert isinstance(found, Aws)
    return found


def parse_topic(value: object, connections: Connections) -> Topic:
    raw = fields(value, {"connection", "topic_arn"})
    connection = aws_connection(connections, raw["connection"])
    region = connection.setting["region"]
    account = connection.setting["account_id"]
    arn = raw["topic_arn"]

    if type(arn) is not str or not re.fullmatch(
        rf"arn:aws:sns:{region}:{account}:[A-Za-z0-9_-]{{1,256}}", arn
    ):
        raise InvalidConfiguration(
            "topic_arn must be an SNS topic in the connection's account and "
            "region"
        )

    return Topic(connection, arn)


def parse_heartbeat(value: object, connections: Connections) -> Heartbeat:
    raw = fields(value, {"connection", "name"})
    name = raw["name"]

    if type(name) is not str or not re.fullmatch(
        r"[a-z][a-z0-9-]{2,39}", name
    ):
        raise InvalidConfiguration("name needs 3 to 40 of a-z, 0-9, and -")

    return Heartbeat(aws_connection(connections, raw["connection"]), name)


def load_access(directory: Path) -> Access:
    path = directory / FILENAME

    if not path.is_file():
        raise InvalidConfiguration(f"{FILENAME} is missing")

    with within(FILENAME):
        raw = fields(
            load_yaml(path),
            {"version", "connections"},
            {"alerts", "heartbeat"},
        )
        connections = Connections.parse(
            {"version": raw["version"], "connections": raw["connections"]},
            CONNECTIONS,
        )
        topic = heartbeat = None

        if "alerts" in raw:
            with within("alerts"):
                topic = parse_topic(raw["alerts"], connections)

        if "heartbeat" in raw:
            with within("heartbeat"):
                heartbeat = parse_heartbeat(raw["heartbeat"], connections)

        return Access(connections, topic, heartbeat)
