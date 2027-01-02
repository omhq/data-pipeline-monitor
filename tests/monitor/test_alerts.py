import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from engine.records import Finding, Level
from engine.store import Happening, Store
from monitor import alerts

HOUR = alerts.INTERVAL_SECONDS
START = 1_800_000_000


def finding(
    thing: str, level: Level = "bad", *, recovered: bool = False, **more: Any
) -> Finding:
    values: dict[str, Any] = {
        "pipeline": "orders",
        "rule": "arrives",
        "message": "not loaded within 5 minutes of landed",
        **more,
    }
    return Finding(
        f"{thing}-{level}-{recovered}",
        kind="problem",
        thing=thing,
        label=f"{thing}.json",
        at_ms=START * 1000,
        level=level,
        recovered=recovered,
        details={"thing_kind": "file"},
        **values,
    )


class AlertTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.sent: list[tuple[str, str]] = []
        self.store = self.enterContext(closing(Store(":memory:")))

    def add(self, *findings: Finding) -> None:
        with self.store.transaction():
            for item in findings:
                self.store.add_finding(item.identifier, item, standing=True)

    def send(self, now: int) -> int:
        def publish(subject: str, message: str) -> None:
            self.sent.append((subject, message))

        return alerts.send(
            {"orders": self.store}, self.directory, publish, now
        )

    def test_first_problem_is_sent_at_once_then_hourly(self) -> None:
        self.add(finding("a"))
        self.assertEqual(self.send(START), 1)
        self.add(finding("b"), finding("c"))
        self.assertEqual(self.send(START + HOUR - 1), 0)
        self.assertEqual(self.send(START + HOUR), 2)
        self.assertEqual(self.send(START + 2 * HOUR), 0)
        self.assertEqual(len(self.sent), 2)
        subject, message = self.sent[1]
        self.assertEqual(subject, "Data Pipeline Monitor: 1 problem in orders")
        self.assertIn("BAD  arrives (2 times)", message)
        self.assertIn("b.json: not loaded within 5 minutes", message)
        self.assertNotIn("a.json", message)

    def test_a_problem_shows_the_steps_around_it(self) -> None:
        with self.store.transaction():
            for number in range(30):
                self.store.add_happening(
                    "orders",
                    "file",
                    "a",
                    Happening(
                        "failed",
                        "worker",
                        str(number),
                        (START + number - 20) * 1000,
                        {"reason": f"try\n{number}"},
                    ),
                )

        self.add(finding("a"), finding("a", rule="valid"))
        self.send(START)
        message = self.sent[0][1]
        self.assertEqual(message.count("(steps are above)"), 1)
        steps = [item for item in message.splitlines() if "failed" in item]
        # The last ten until the problem, and the nine after it.
        self.assertEqual(len(steps), 19)
        self.assertTrue(steps[0].endswith("failed  reason: try 11"), steps)
        self.assertTrue(steps[-1].endswith("failed  reason: try 29"), steps)
        self.assertIn("some steps are left out", message)

    def test_only_a_bad_problem_has_a_recovery_worth_an_email(self) -> None:
        self.add(
            finding("fine", "good"),
            finding("odd", "warning"),
            finding("odd", "good", recovered=True),
        )
        self.assertEqual(self.send(START), 0)
        self.add(finding("a"), finding("a", "good", recovered=True))
        self.assertEqual(self.send(START), 1)
        subject, message = self.sent[0]
        self.assertIn("recovered in orders", subject)
        self.assertIn("FIXED  arrives", message)
        self.assertNotIn("odd", message)

    def test_a_failed_email_is_sent_again(self) -> None:
        self.add(finding("a"))

        def fail(subject: str, message: str) -> None:
            raise RuntimeError

        with self.assertRaises(RuntimeError):
            alerts.send({"orders": self.store}, self.directory, fail, START)

        self.assertEqual(self.send(START), 1)

    def test_a_flood_of_strange_text_still_makes_one_short_email(
        self,
    ) -> None:
        self.add(
            *(
                finding(
                    f"{number}\0\n" + "é" * 5000,
                    pipeline=f"p{number % 60}",
                    rule=f"r{number % 7}",
                )
                for number in range(3000)
            )
        )
        self.send(START)
        subject, message = self.sent[0]
        self.assertLessEqual(len(message.encode()), alerts.MAX_BYTES + 100)
        self.assertNotIn("\0", message)
        self.assertLessEqual(len(subject), 100)


if __name__ == "__main__":
    unittest.main()
