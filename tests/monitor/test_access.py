import re
import unittest
from pathlib import Path

from monitor.access import load_access
from nodes.node import create_nodes
from nodes.workbench import Workbench
from observations.configuration import InvalidConfiguration
from observations.yaml import parse_yaml

from .support import ACCESS, MonitorTestCase

ROOT = Path(__file__).resolve().parents[2]
TOPIC = "arn:aws:sns:us-east-1:111111111111:alerts"


class AccessTests(MonitorTestCase):
    def test_alerts_and_heartbeat_use_a_connector(self) -> None:
        self.write(
            {
                **ACCESS,
                "alerts": {"connector": "aws", "topic_arn": TOPIC},
                "heartbeat": {"connector": "aws", "name": "my-monitor"},
            }
        )
        access = load_access(self.config)
        assert access.topic is not None and access.heartbeat is not None
        self.assertEqual(access.topic.arn, TOPIC)
        self.assertIs(
            access.heartbeat.connector, access.approved.connectors["aws"]
        )

    def test_mistakes_are_explained(self) -> None:
        for change, message in (
            ({"bukcet": "typo"}, "Unknown settings: bukcet"),
            (
                {"alerts": {"connector": "db", "topic_arn": TOPIC}},
                "alerts: .*Available: aws",
            ),
            (
                {
                    "alerts": {
                        "connector": "aws",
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
            r"```yaml\n(version: 1\nconnectors:.*?)```", guide, re.S
        )
        assert block is not None
        (self.config / "access.yaml").write_text(block[1])
        approved = load_access(self.config).approved
        shown = 0

        totals = (ROOT / "docs/ENGINE.md").read_text().split("```yaml\n")[3]
        definition = parse_yaml(totals.split("```")[0])
        checked = Workbench(approved).check(definition)
        self.assertTrue(checked["valid"], checked)

        for text in re.findall(r"```yaml\n(nodes:.*?)```", guide, re.S):
            for name, node in parse_yaml(text)["nodes"].items():
                if "python" not in node:
                    create_nodes({name: node}, approved)
                    shown += 1

        self.assertGreaterEqual(shown, 5)


if __name__ == "__main__":
    unittest.main()
