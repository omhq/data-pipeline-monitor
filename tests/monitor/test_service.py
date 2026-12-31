import json
import time
import unittest
from typing import Any
from unittest.mock import patch

from monitor import events, service
from nodes.errors import NodeError

from .support import ACCESS, MonitorTestCase, jobs

HEARTBEAT = {
    **ACCESS,
    "heartbeat": {"connection": "aws", "name": "my-monitor"},
}


class ServiceTests(MonitorTestCase):
    def say(self, seconds_ago: int, **fields: Any) -> None:
        at_ms = int((time.time() - seconds_ago) * 1000)
        self.logs.lines.append((at_ms, json.dumps(fields)))

    def cycle(self) -> dict[str, Any]:
        self.service.cycle()
        return service.read_status(self.data)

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

    def test_a_source_that_stays_unreadable_is_an_issue(self) -> None:
        self.start()
        self.publish("jobs", jobs())
        self.publish("others", jobs())

        with patch.object(
            self.logs, "call", side_effect=NodeError("access_denied", "why")
        ):
            self.assertTrue(self.cycle()["healthy"])
            state = self.service.watches["jobs"].runner.states["app"]
            assert state.problem_since_ms is not None
            state.problem_since_ms -= 60_000
            status = self.again()

        self.assertEqual(
            status["issues"], ["source_unreadable: jobs.app (access_denied)"]
        )
        source = status["definitions"]["jobs"]["sources"]["app"]
        self.assertEqual(source["problem"], "access_denied")
        self.assertTrue(self.again()["healthy"])

    def test_records_without_an_id_are_shown(self) -> None:
        self.start()
        self.say(60, at="start", jobb="typo")
        self.publish("jobs", jobs())
        source = self.cycle()["definitions"]["jobs"]["sources"]["app"]
        self.assertEqual(source["records_without_id"], {"jobs.started": 1})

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
        self.assertNotIn(
            "private", (self.data / service.STATUS_FILENAME).read_text()
        )

    def test_a_definition_that_lost_its_access_is_refused(self) -> None:
        self.start()
        self.publish("jobs", jobs())
        self.publish("others", jobs())
        smaller = {**ACCESS["connections"]["aws"], "log_groups": ["/else"]}
        self.start({"version": 1, "connections": {"aws": smaller}})
        status = self.cycle()
        self.assertEqual(
            status["issues"],
            ["definition_refused: jobs", "definition_refused: others"],
        )

    def test_heartbeat_reports_health_once_a_minute(self) -> None:
        self.start(HEARTBEAT)
        heartbeat = self.access.heartbeat
        assert heartbeat is not None

        with patch.object(
            heartbeat.connection, "call", return_value={}
        ) as call:
            self.service.cycle()
            self.service.cycle()

        call.assert_called_once()
        arguments = call.call_args.args[2]
        metric = json.loads(arguments[1].partition("=")[2])[0]
        self.assertEqual(metric["Value"], 1)
        self.assertEqual(
            metric["Dimensions"], [{"Name": "Monitor", "Value": "my-monitor"}]
        )

    def test_status_notices_a_stopped_monitor(self) -> None:
        self.assertFalse(service.is_running(self.data))
        self.start()
        self.service.cycle()
        self.assertTrue(service.is_running(self.data))
        self.assertTrue(service.read_status(self.data)["healthy"])

        with patch.object(service, "STALE_SECONDS", -5):
            self.assertFalse(service.is_running(self.data))
            self.assertEqual(
                service.read_status(self.data)["issues"], ["monitor_stopped"]
            )


if __name__ == "__main__":
    unittest.main()
