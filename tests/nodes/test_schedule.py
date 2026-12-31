import hashlib
import unittest
from datetime import UTC, datetime
from typing import Any

from nodes.connections import Connections
from nodes.registry import create_nodes
from observations.configuration import InvalidConfiguration

from .support import span


def at(text: str) -> int:
    moment = datetime.fromisoformat(text).replace(tzinfo=UTC)
    return round(moment.timestamp() * 1000)


def due(start: str, end: str, **settings: Any) -> list[dict[str, Any]]:
    source = {"node": "schedule", **settings}
    node = create_nodes({"due": source}, Connections({}))["due"]
    return [
        dict(item.fields) for item in node.records(span(at(start), at(end)))
    ]


class ScheduleTests(unittest.TestCase):
    def test_repeats_from_midnight(self) -> None:
        found = due("2026-01-01T00:01", "2026-01-01T00:30", repeat="15m")
        self.assertEqual(
            [item["name"] for item in found], ["2026-01-01T00:15:00Z"]
        )
        # The end belongs to the next read.
        found = due("2026-01-01T00:30", "2026-01-01T00:45", repeat="15m")
        self.assertEqual(
            [item["name"] for item in found], ["2026-01-01T00:30:00Z"]
        )

    def test_local_time_follows_the_clocks(self) -> None:
        found = due(
            "2026-03-27T00:00",
            "2026-03-31T00:00",
            at="09:00",
            timezone="Europe/London",
            days=["friday", "sunday", "monday"],
            format="orders-%Y%m%d",
        )
        self.assertEqual(
            [(item["name"], item["time"][11:16]) for item in found],
            [
                ("orders-20260327", "09:00"),
                ("orders-20260329", "08:00"),
                ("orders-20260330", "08:00"),
            ],
        )

    def test_a_local_day_can_be_another_day_in_utc(self) -> None:
        found = due(
            "2026-01-01T00:00",
            "2026-01-02T00:00",
            at=["08:00", "20:00"],
            timezone="Asia/Tokyo",
        )
        self.assertEqual(
            [(item["date"], item["time"][:16]) for item in found],
            [
                ("2026-01-01", "2026-01-01T11:00"),
                ("2026-01-02", "2026-01-01T23:00"),
            ],
        )

    def test_the_name_can_be_a_hash(self) -> None:
        found = due(
            "2026-01-01T00:00", "2026-01-01T00:01", repeat="1m", hash=24
        )
        wanted = hashlib.sha256(b"2026-01-01T00:00:00Z").hexdigest()[:24]
        self.assertEqual(found[0]["name"], wanted)

    def test_unusable_settings_are_explained(self) -> None:
        for change, message in (
            ({}, "either repeat or at"),
            ({"repeat": "1h", "at": "09:00"}, "either repeat or at"),
            ({"repeat": "7m"}, "divide evenly"),
            ({"at": "9am"}, "in quotes"),
            ({"at": "09:00", "timezone": "Mars"}, "time zone such as"),
            ({"at": "09:00", "days": ["funday"]}, "Use a list of monday"),
            ({"repeat": "1h", "connection": "aws"}, "needs no connection"),
        ):
            with (
                self.subTest(change=change),
                self.assertRaisesRegex(InvalidConfiguration, message),
            ):
                due("2026-01-01T00:00", "2026-01-02T00:00", **change)


if __name__ == "__main__":
    unittest.main()
