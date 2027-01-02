import json
import time
import unittest
from typing import Any
from unittest.mock import patch

from connectors.errors import ReadError
from monitor import events
from monitor.connectors import SavedConnectors
from monitor.status import STATUS_FILENAME, is_running, read_status
from tests.readers.support import AWS

from .support import SETTINGS, MonitorTestCase, jobs

HEARTBEAT = {
    **SETTINGS,
    "heartbeat": {"connector": "aws", "name": "my-monitor"},
}


class ServiceTests(MonitorTestCase):
    def say(self, seconds_ago: int, **fields: Any) -> None:
        at_ms = int((time.time() - seconds_ago) * 1000)
        self.logs.lines.append((at_ms, json.dumps(fields)))

    def cycle(self) -> dict[str, Any]:
        self.service.cycle()
        return read_status(self.data)

    def again(self) -> dict[str, Any]:
        """Run one more cycle, without waiting to look at the source."""
        for watch in self.service.watches.values():
            for state in watch.runner.states.values():
                state.next_read_ms = 0

        return self.cycle()

    def levels(self, **options: Any) -> list[tuple[str, str]]:
        return [
            (item["thing"], item["level"])
            for item in events.read_events(self.data, **options)
        ]

    def test_nothing_to_follow_is_healthy(self) -> None:
        self.start()
        self.assertTrue(self.cycle()["healthy"])

    def test_follows_what_is_live_as_it_changes(self) -> None:
        self.start()
        self.say(60, at="start", job="a")
        self.publish("jobs", jobs())
        status = self.cycle()
        self.assertTrue(status["healthy"])
        self.assertEqual(status["definitions"]["jobs"]["version"], 1)
        self.assertEqual(self.levels(), [("a", "bad")])

        # The new version remembers what was read, and reports it only once.
        self.publish("jobs", jobs(otherwise="warning"))
        self.assertEqual(self.again()["definitions"]["jobs"]["version"], 2)
        self.assertEqual(self.levels(), [("a", "bad")])

        self.definitions.stop("jobs")
        self.assertEqual(self.again()["definitions"], {})
        self.assertEqual(self.levels(), [("a", "bad")])

    def test_events_can_be_filtered(self) -> None:
        self.start()
        self.say(60, at="start", job="a")
        self.say(50, at="start", job="b")
        self.say(40, at="done", job="b")
        self.publish("jobs", jobs())
        self.service.cycle()
        self.assertEqual(
            self.levels(), [("a", "bad"), ("b", "bad"), ("b", "good")]
        )
        self.assertEqual(
            self.levels(levels=["bad"], current=True), [("a", "bad")]
        )
        self.assertEqual(self.levels(thing="b", limit=1), [("b", "good")])
        self.assertEqual(self.levels(pipeline="other"), [])

    def test_an_event_shows_what_happened_to_the_thing(self) -> None:
        self.start()
        self.say(60, at="start", job="a")
        self.say(40, at="done", job="a")
        self.say(40, at="done", job="b")
        self.publish("jobs", jobs())
        self.service.cycle()
        late, _ = events.read_events(self.data, thing="a")
        self.assertEqual(late["level"], "bad")
        self.assertTrue(late["trace_complete"])
        # The trace goes on after the problem, so it shows the recovery too.
        self.assertEqual(
            [step["event"] for step in late["trace"]], ["started", "done"]
        )
        self.assertLess(late["trace"][0]["at"], late["at"])
        self.assertLess(late["at"], late["trace"][1]["at"])

    def test_a_source_that_stays_unreadable_is_an_issue(self) -> None:
        self.start()
        self.publish("jobs", jobs())
        self.publish("others", jobs())

        with patch.object(
            self.logs, "request", side_effect=ReadError("access_denied", "why")
        ):
            self.assertTrue(self.cycle()["healthy"])
            state = self.service.watches["jobs"].runner.states["app"]
            assert state.problem_since_ms is not None
            state.problem_since_ms -= 60_000
            status = self.again()

        self.assertEqual(
            status["issues"], ["node_unreadable: jobs.app (access_denied)"]
        )
        node = status["definitions"]["jobs"]["nodes"]["app"]
        self.assertEqual(node["problem"], "access_denied")
        self.assertTrue(self.again()["healthy"])

    def test_records_without_an_id_are_shown(self) -> None:
        self.start()
        self.say(60, at="start", jobb="typo")
        self.publish("jobs", jobs())
        node = self.cycle()["definitions"]["jobs"]["nodes"]["app"]
        self.assertEqual(node["records_without_id"], {"jobs.started": 1})

    def test_one_broken_definition_does_not_stop_another(self) -> None:
        self.start()
        self.publish("first", jobs())
        self.publish("second", jobs())
        self.say(60, at="start", job="a")
        self.service.refresh()

        with patch.object(
            self.service.watches["first"].engine,
            "check",
            side_effect=RuntimeError("private"),
        ):
            status = self.cycle()

        self.assertEqual(status["issues"], ["checks_of_first_failed"])
        self.assertEqual(self.levels(), [("a", "bad")])
        self.assertNotIn("private", (self.data / STATUS_FILENAME).read_text())

    def test_a_definition_that_lost_its_access_is_refused(self) -> None:
        self.start()
        self.publish("jobs", jobs())
        self.publish("others", jobs())
        self.assertTrue(self.cycle()["healthy"])

        # It notices without a restart, and stops reading right away.
        self.connect("aws", {**AWS, "log_groups": ["/else"]})
        status = self.cycle()
        self.assertEqual(self.service.watches, {})
        self.assertEqual(self.definitions.refused().keys(), {"jobs", "others"})
        self.assertEqual(
            status["issues"],
            ["definition_refused: jobs", "definition_refused: others"],
        )

        self.connect("aws", AWS)
        self.service.refresh()
        self.assertEqual(self.service.watches.keys(), {"jobs", "others"})

    def test_settings_that_lost_their_connector_are_an_issue(self) -> None:
        self.start(HEARTBEAT)

        with patch.object(self.logs, "request", return_value={}):
            self.assertTrue(self.cycle()["healthy"])

        SavedConnectors(self.approvals).remove("aws")
        self.assertIn("settings_refused: heartbeat", self.cycle()["issues"][0])

    def test_heartbeat_reports_health_once_a_minute(self) -> None:
        self.start(HEARTBEAT)
        heartbeat = self.access.heartbeat
        assert heartbeat is not None

        with patch.object(
            heartbeat.connector, "request", return_value={}
        ) as call:
            self.service.cycle()
            self.service.cycle()

        call.assert_called_once()
        [metric] = call.call_args.args[2]["MetricData"]
        self.assertEqual(metric["Value"], 1)
        self.assertEqual(
            metric["Dimensions"], [{"Name": "Monitor", "Value": "my-monitor"}]
        )

    def test_status_notices_a_stopped_monitor(self) -> None:
        self.assertFalse(is_running(self.data))
        self.start()
        self.service.cycle()
        self.assertTrue(is_running(self.data))
        self.assertTrue(read_status(self.data)["healthy"])

        with patch("monitor.status.STALE_SECONDS", -5):
            self.assertFalse(is_running(self.data))
            self.assertEqual(
                read_status(self.data)["issues"], ["monitor_stopped"]
            )


if __name__ == "__main__":
    unittest.main()
