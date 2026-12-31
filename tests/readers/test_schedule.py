import hashlib
import unittest
from datetime import UTC, datetime
from typing import Any

from connectors.approved import Approved
from nodes.node import create_nodes
from observations.configuration import InvalidConfiguration

from .support import span


def at(text: str) -> int:
    moment = datetime.fromisoformat(text).replace(tzinfo=UTC)
    return round(moment.timestamp() * 1000)


def due(
    start: str, end: str, schedule: object, **settings: Any
) -> list[dict[str, Any]]:
    source = {"schedule": schedule, **settings}
    node = create_nodes({"due": source}, Approved({}))["due"]
    return [
        dict(item.fields) for item in node.records(span(at(start), at(end)))
    ]


class ScheduleTests(unittest.TestCase):
    def test_repeats_from_midnight(self) -> None:
        found = due("2026-01-01T00:01", "2026-01-01T00:30", schedule="15m")
        self.assertEqual(
            [item["name"] for item in found], ["2026-01-01T00:15:00Z"]
        )
        # The end belongs to the next read.
        found = due("2026-01-01T00:30", "2026-01-01T00:45", schedule="15m")
        self.assertEqual(
            [item["name"] for item in found], ["2026-01-01T00:30:00Z"]
        )

    def test_local_time_follows_the_clocks(self) -> None:
        found = due(
            "2026-03-27T00:00",
            "2026-03-31T00:00",
            schedule="09:00",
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
            schedule=["08:00", "20:00"],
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
            "2026-01-01T00:00", "2026-01-01T00:01", schedule="1m", hash=24
        )
        wanted = hashlib.sha256(b"2026-01-01T00:00:00Z").hexdigest()[:24]
        self.assertEqual(found[0]["name"], wanted)

    def test_unusable_settings_are_explained(self) -> None:
        for change, message in (
            ({"schedule": "7m"}, "divide evenly"),
            ({"schedule": "9am"}, "in quotes"),
            ({"schedule": []}, "in quotes"),
            ({"timezone": "Mars"}, "time zone such as"),
            ({"days": ["funday"]}, "Use a list of monday"),
            ({"connector": "aws"}, "needs no connector"),
        ):
            with (
                self.subTest(change=change),
                self.assertRaisesRegex(InvalidConfiguration, message),
            ):
                due(
                    "2026-01-01T00:00",
                    "2026-01-02T00:00",
                    **{"schedule": "09:00", **change},
                )


if __name__ == "__main__":
    unittest.main()
