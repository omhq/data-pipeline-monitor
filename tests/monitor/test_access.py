import re
import unittest
from pathlib import Path

from connectors.approved import Approved, make_connector
from monitor.access import load_access
from monitor.connectors import SavedConnectors
from nodes.node import create_nodes
from nodes.workbench import Workbench
from observations.configuration import InvalidConfiguration
from observations.yaml import parse_yaml
from tests.readers.support import AWS

from .support import SETTINGS, MonitorTestCase, jobs

ROOT = Path(__file__).resolve().parents[2]
TOPIC = "arn:aws:sns:us-east-1:111111111111:alerts"


class AccessTests(MonitorTestCase):
    def test_alerts_and_heartbeat_use_a_connector(self) -> None:
        self.connect("aws", AWS)
        self.write(
            {
                **SETTINGS,
                "alerts": {"connector": "aws", "topic_arn": TOPIC},
                "heartbeat": {"connector": "aws", "name": "my-monitor"},
            }
        )
        access = load_access(self.config, self.approvals)
        self.assertIsNone(access.problem())
        assert access.topic is not None and access.heartbeat is not None
        self.assertEqual(access.topic.arn, TOPIC)
        self.assertIs(
            access.heartbeat.connector, access.approved.connectors["aws"]
        )

    def test_mistakes_are_explained(self) -> None:
        self.connect("aws", AWS)
        topic = {"connector": "aws", "topic_arn": TOPIC}

        for change, message in (
            ({"bukcet": "typo"}, "Unknown settings: bukcet"),
            ({"python": "yes"}, "python is true or false"),
            ({"alerts": {**topic, "topic_arn": "me"}}, "alerts: topic_arn"),
        ):
            with self.subTest(change=change):
                self.write({**SETTINGS, **change})

                with self.assertRaisesRegex(InvalidConfiguration, message):
                    load_access(self.config, self.approvals)

        for change, message in (
            ({"connector": "db"}, "alerts: .*Available: aws"),
            (
                {"topic_arn": TOPIC.replace("us-east-1", "eu-west-1")},
                "alerts: topic_arn must be",
            ),
        ):
            with self.subTest(change=change):
                self.write({**SETTINGS, "alerts": {**topic, **change}})
                access = load_access(self.config, self.approvals)
                self.assertRegex(access.problem() or "", message)

    def test_nothing_is_approved_until_a_person_does(self) -> None:
        approved = load_access(self.config, self.approvals).approved
        self.assertEqual(
            approved.describe(), {"connectors": {}, "python_allowed": False}
        )

    def test_a_saved_connector_is_used_right_away(self) -> None:
        saved = load_access(self.config, self.approvals).approved.connectors
        self.connect("aws", AWS)
        first = saved["aws"]
        self.assertIs(saved["aws"], first)
        self.connect("aws", {**AWS, "log_groups": ["/else"]})
        self.assertEqual(saved["aws"].allows()["log_groups"], ["/else"])
        SavedConnectors(self.approvals).remove("aws")
        self.assertEqual(dict(saved), {})

        with self.assertRaisesRegex(InvalidConfiguration, "kind is one of"):
            self.connect("aws", {"kind": "other"})

    def test_a_read_only_folder_cannot_be_changed(self) -> None:
        self.connect("aws", AWS)
        database = self.approvals / "access.sqlite3"
        before = database.read_bytes()
        database.chmod(0o400)
        self.approvals.chmod(0o500)
        self.addCleanup(self.approvals.chmod, 0o700)
        self.assertEqual(
            list(load_access(self.config, self.approvals).approved.connectors),
            ["aws"],
        )

        with self.assertRaisesRegex(InvalidConfiguration, "make connect"):
            self.connect("more", AWS)

        self.assertEqual(database.read_bytes(), before)

    def test_it_knows_which_definitions_use_a_connector(self) -> None:
        self.start()
        self.publish("first", jobs())
        self.publish("second", jobs())
        self.definitions.save_draft("third", jobs())
        self.assertEqual(self.definitions.users("aws"), ["first", "second"])
        self.assertEqual(self.definitions.users("other"), [])

    def test_the_guide_shows_connectors_that_work(self) -> None:
        guide = (ROOT / "docs/NODES.md").read_text()
        connectors = {
            name: make_connector(parse_yaml(text))
            for name, text in re.findall(
                r"```yaml\n# ([a-z_]+)\.yaml\n(.*?)```", guide, re.S
            )
        }
        approved = Approved(connectors, python=True)
        shown = 0

        totals = (ROOT / "docs/ENGINE.md").read_text().split("```yaml\n")[3]
        definition = parse_yaml(totals.split("```")[0])
        checked = Workbench(approved).check(definition)
        self.assertTrue(checked["valid"], checked)

        for text in re.findall(r"```yaml\n(nodes:.*?)```", guide, re.S):
            create_nodes(parse_yaml(text)["nodes"], approved)
            shown += 1

        self.assertGreaterEqual(shown, 6)


if __name__ == "__main__":
    unittest.main()
