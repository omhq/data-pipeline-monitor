import re
import unittest
from pathlib import Path

from monitor.access import load_access
from nodes.registry import create_nodes
from observations.configuration import InvalidConfiguration
from observations.yaml import parse_yaml

from .support import ACCESS, MonitorTestCase

ROOT = Path(__file__).resolve().parents[2]
TOPIC = "arn:aws:sns:us-east-1:111111111111:alerts"


class AccessTests(MonitorTestCase):
    def test_alerts_and_heartbeat_use_a_connection(self) -> None:
        self.write(
            {
                **ACCESS,
                "alerts": {"connection": "aws", "topic_arn": TOPIC},
                "heartbeat": {"connection": "aws", "name": "my-monitor"},
            }
        )
        access = load_access(self.config)
        assert access.topic is not None and access.heartbeat is not None
        self.assertEqual(access.topic.arn, TOPIC)
        self.assertIs(
            access.heartbeat.connection, access.connections.connections["aws"]
        )

    def test_mistakes_are_explained(self) -> None:
        for change, message in (
            ({"bukcet": "typo"}, "Unknown settings: bukcet"),
            (
                {"alerts": {"connection": "db", "topic_arn": TOPIC}},
                "alerts: .*Available: aws",
            ),
            (
                {
                    "alerts": {
                        "connection": "aws",
                        "topic_arn": TOPIC.replace("us-east-1", "eu-west-1"),
                    }
                },
                "alerts: topic_arn must be",
            ),
        ):
            with self.subTest(change=change):
                self.write({**ACCESS, **change})

                with self.assertRaisesRegex(InvalidConfiguration, message):
                    load_access(self.config)

        (self.config / "access.yaml").unlink()

        with self.assertRaisesRegex(InvalidConfiguration, "is missing"):
            load_access(self.config)

    def test_the_guide_shows_access_that_works(self) -> None:
        guide = (ROOT / "docs/NODES.md").read_text()
        block = re.search(
            r"```yaml\n(version: 1\nconnections:.*?)```", guide, re.S
        )
        assert block is not None
        (self.config / "access.yaml").write_text(block[1])
        connections = load_access(self.config).connections
        shown = 0

        for text in re.findall(r"```yaml\n(sources:.*?)```", guide, re.S):
            for name, source in parse_yaml(text)["sources"].items():
                if source["node"] != "python":
                    create_nodes({name: source}, connections)
                    shown += 1

        self.assertGreaterEqual(shown, 4)


if __name__ == "__main__":
    unittest.main()
