import unittest

from .support import HOUR, Run, load, said, shuffled_run

DAY = {"region": "east", "day": "2026-12-30"}
RECORDS = (
    said(
        "queue",
        0,
        type="order_placed",
        order={"id": 1, "items": 3, "amount": "10.10"},
    ),
    said(
        "queue",
        1,
        type="order_placed",
        order={"id": 2, "items": 1, "amount": "0.20"},
    ),
    said(
        "database",
        10,
        table="shipments",
        order_id="1",
        shipment_id="a",
        item_count=2,
    ),
    said(
        "database",
        11,
        table="shipments",
        order_id="1",
        shipment_id="b",
        item_count=1,
    ),
    said(
        "database",
        12,
        table="shipments",
        order_id="2",
        shipment_id="c",
        item_count=1,
    ),
    said("queue", 20, type="delivered", shipment="a"),
    said("queue", 21, type="delivered", shipment="b"),
    said("database", 60, table="report_orders", order_id=1, **DAY),
    said("database", 60, table="report_orders", order_id=2, **DAY),
    said("database", 61, table="reports", order_count=2, total="10.30", **DAY),
)
REPORT = '["east", "2026-12-30"]'


class OrderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.definition = load("orders")
        self.run_ = Run(self, self.definition)

    def found(self) -> dict[tuple[str, str], tuple[str, str]]:
        return {
            (item.rule, item.thing): (item.level, item.message)
            for item in self.run_.store.standing()
        }

    def test_split_is_followed_across_two_sources(self) -> None:
        self.run_.tell(*RECORDS)
        self.run_.read_until(73 * 60)
        found = self.found()
        self.assertEqual(found["every_item_shipped", "1"][0], "good")
        self.assertEqual(found["every_shipment_delivered", "1"][0], "good")
        self.assertEqual(
            found["every_shipment_delivered", "2"],
            (
                "bad",
                "0 of 1 ships_in delivered (missing: c) "
                "within 72 hours of placed",
            ),
        )

    def test_merge_checks_count_and_exact_total(self) -> None:
        self.run_.tell(*RECORDS)
        self.run_.read_until(80)
        found = self.found()
        self.assertEqual(found["report_has_all_orders", REPORT][0], "good")
        self.assertEqual(found["report_total", REPORT][0], "good")

    def test_missing_order_makes_the_merge_wrong(self) -> None:
        self.run_.tell(*(item for item in RECORDS if item != RECORDS[8]))
        self.run_.read_until(80)
        found = self.found()
        self.assertEqual(
            found["report_has_all_orders", REPORT],
            (
                "bad",
                "number of counts is 1, expected 2 (reported orders) "
                "within 10 minutes of reported",
            ),
        )
        self.assertEqual(found["report_total", REPORT][0], "warning")

    def test_problem_is_seen_through_a_merge_and_a_split(self) -> None:
        self.run_.tell(*RECORDS)
        self.run_.read_until(74 * 60)
        self.assertEqual(self.found()["report_delivered", REPORT][0], "bad")
        self.run_.tell(said("queue", 75 * 60, type="delivered", shipment="c"))
        self.run_.read_until(75 * 60)
        self.assertEqual(
            self.found()["report_delivered", REPORT],
            ("good", "3 of 3 counts ships_in delivered"),
        )

    def test_lost_id_can_only_be_checked_as_a_total(self) -> None:
        self.run_.tell(
            said("database", 0, table="summaries", day="mon", order_count=0)
        )
        self.run_.read_until(1)
        self.assertEqual(self.found()["summary_not_empty", "mon"][0], "bad")

    def test_clock_source_notices_that_nothing_arrived(self) -> None:
        self.run_.tell(
            said("clock", 0, day="mon"),
            said("clock", 24 * 60, day="tue"),
            said("database", 30, table="summaries", day="mon", order_count=5),
        )
        self.run_.read_until(26 * 60)
        found = self.found()
        self.assertEqual(found["summary_every_day", "mon"][0], "good")
        self.assertEqual(found["summary_every_day", "tue"][0], "bad")

    def test_unreadable_value_is_a_warning_not_a_guess(self) -> None:
        self.run_.tell(
            said("database", 0, table="summaries", day="mon", order_count="?")
        )
        [finding] = self.run_.read_until(1)[:1]
        self.assertEqual((finding.kind, finding.level), ("unclear", "warning"))

    def test_any_order_and_repeats_give_the_same_answers(self) -> None:
        expected = Run(self, self.definition)
        expected.tell(*RECORDS)
        expected.read_until(75 * 60)

        for seed in range(150):
            with self.subTest(seed=seed):
                self.assertEqual(
                    shuffled_run(
                        self, self.definition, RECORDS, 75 * 60, seed
                    ).answers(),
                    expected.answers(),
                )

    def test_forgetting_does_not_change_conclusions(self) -> None:
        self.run_.tell(*RECORDS)
        self.run_.read_until(75 * 60)
        self.run_.read_until(1000 * 60)

        with self.assertRaises(ValueError):
            self.run_.engine.forget(72 * HOUR)

        self.run_.engine.forget(200 * HOUR)
        self.assertEqual(self.run_.store.standing(), [])
        self.run_.tell(
            said("queue", 1001 * 60, type="delivered", shipment="c")
        )
        self.assertEqual(self.run_.read_until(1100 * 60), [])


if __name__ == "__main__":
    unittest.main()
