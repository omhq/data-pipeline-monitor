import random
import unittest
from typing import Any

from engine.records import Batch, Record

from .support import MINUTE, Run, Said, load, said, shuffled_run


def landed(minutes: float, file: str, path: str) -> Said:
    return said(
        "uploads",
        minutes,
        detail={"object": {"version-id": file, "key": path}},
    )


def stage(minutes: float, name: str, file: str, **fields: Any) -> Said:
    return said("worker", minutes, stage=name, version_id=file, **fields)


def loaded(minutes: float, file: str, rows: int) -> Said:
    return stage(
        minutes, "COMPLETED", file, snowflake_load="LOADED", rows_loaded=rows
    )


def unpacked(minutes: float, file: str, count: int) -> Said:
    return stage(
        minutes,
        "COMPLETED",
        file,
        processing_kind="ARCHIVE",
        snowflake_load="SKIPPED",
        child_count=count,
    )


ZIP = (
    landed(0, "zip", "incoming/a.zip"),
    stage(1, "CHILD_WRITTEN", "zip", key="incoming/_x/1.csv"),
    stage(1, "CHILD_WRITTEN", "zip", key="incoming/_x/2.csv"),
    unpacked(2, "zip", 2),
    landed(1.1, "one", "incoming/_x/1.csv"),
    landed(1.2, "two", "incoming/_x/2.csv"),
    loaded(3, "one", 10),
)


def random_records(chooser: random.Random) -> list[Said]:
    """Make up files that share paths, repeat, and arrive half finished."""
    records = []

    for _ in range(chooser.randint(3, 15)):
        minutes = chooser.randint(0, 60)
        file = f"f{chooser.randint(0, 4)}"
        path = chooser.choice(("a", "small/b", "slow/c"))
        records.append(
            chooser.choice(
                (
                    landed(minutes, file, f"incoming/{path}"),
                    loaded(minutes, file, chooser.choice((0, 5, 2000))),
                    unpacked(minutes, file, chooser.randint(0, 2)),
                    stage(minutes, "QUARANTINED", file),
                    stage(
                        minutes, "CHILD_WRITTEN", file, key=f"incoming/{path}"
                    ),
                )
            )
        )

    return records


class FileTests(unittest.TestCase):
    def setUp(self) -> None:
        self.definition = load("files")
        self.run_ = Run(self, self.definition)

    def levels(self) -> dict[tuple[str, str], str]:
        """Return the latest conclusion for each rule and thing."""
        return {
            (item.rule, item.thing): item.level
            for item in self.run_.store.standing()
        }

    def test_file_that_never_loads_is_bad_after_twenty_minutes(self) -> None:
        self.run_.tell(landed(0, "f", "incoming/a.csv"))
        self.assertEqual(self.run_.read_until(19.9), [])
        [finding] = self.run_.read_until(20)
        self.assertEqual(finding.level, "bad")
        self.assertEqual(finding.label, "incoming/a.csv")
        self.assertEqual(finding.at_ms, 20 * MINUTE)
        self.assertEqual(
            finding.message,
            "not loaded or unpacked within 20 minutes of landed",
        )
        self.assertEqual(self.run_.read_until(500), [])

        self.run_.tell(loaded(501, "f", 5))
        recovered = {item.rule: item for item in self.run_.read_until(502)}[
            "reached_the_end"
        ]
        self.assertEqual(recovered.level, "good")
        self.assertTrue(recovered.recovered)

    def test_nothing_is_missing_while_a_source_is_unread(self) -> None:
        self.run_.tell(landed(0, "f", "incoming/a.csv"))
        self.run_.engine.take(Batch("uploads", (), 500 * MINUTE))
        self.assertEqual(self.run_.engine.check(), [])
        self.run_.engine.take(Batch("worker", (), 10 * MINUTE))
        self.assertEqual(self.run_.engine.check(), [])
        self.run_.engine.take(Batch("worker", (), 21 * MINUTE))
        self.assertEqual(len(self.run_.engine.check()), 1)

    def test_row_limits_depend_on_the_path(self) -> None:
        self.run_.tell(
            landed(0, "empty", "incoming/a.csv"),
            loaded(1, "empty", 0),
            landed(0, "big", "incoming/big.csv"),
            loaded(1, "big", 5000),
            landed(0, "small", "incoming/small/a.csv"),
            loaded(1, "small", 1000),
            landed(0, "over", "incoming/small/b.csv"),
            loaded(1, "over", 1001),
        )
        self.run_.read_until(30)
        levels = self.levels()
        self.assertEqual(levels["has_rows", "empty"], "warning")
        self.assertEqual(levels["reached_the_end", "empty"], "good")
        self.assertNotIn(("usual_size", "big"), levels)
        self.assertEqual(levels["usual_size", "small"], "good")
        self.assertEqual(levels["usual_size", "over"], "warning")

    def test_a_group_can_replace_a_rule(self) -> None:
        self.run_.tell(landed(0, "slow", "incoming/slow/a.csv"))
        self.assertEqual(self.run_.read_until(119), [])
        self.assertEqual(self.run_.read_until(120)[0].level, "bad")

    def test_rejected_file_is_bad_at_once_and_clears(self) -> None:
        self.run_.tell(
            landed(0, "f", "incoming/a.csv"), stage(1, "QUARANTINED", "f")
        )
        [finding] = self.run_.read_until(2)
        self.assertEqual(
            (finding.rule, finding.level), ("not_rejected", "bad")
        )
        self.run_.tell(loaded(3, "f", 5))
        self.run_.read_until(4)
        self.assertEqual(self.levels()["not_rejected", "f"], "good")

    def test_zip_waits_for_every_file_inside(self) -> None:
        self.run_.tell(*ZIP)
        self.run_.read_until(40)
        found = {
            item.rule: item
            for item in self.run_.store.standing()
            if item.thing == "zip"
        }
        self.assertEqual(found["zip_complete"].level, "good")
        self.assertEqual(found["zip_contents_loaded"].level, "bad")
        self.assertIn(
            "1 of 2 unpacks_to loaded or unpacked (missing: two)",
            found["zip_contents_loaded"].message,
        )
        self.assertEqual(self.levels()["reached_the_end", "two"], "bad")

        self.run_.tell(loaded(41, "two", 3))
        self.run_.read_until(42)
        self.assertEqual(self.levels()["zip_contents_loaded", "zip"], "good")

    def test_zip_file_that_never_landed_still_counts(self) -> None:
        self.run_.tell(
            landed(0, "zip", "incoming/a.zip"),
            stage(1, "CHILD_WRITTEN", "zip", key="incoming/_x/1.csv"),
            unpacked(2, "zip", 1),
        )
        self.run_.read_until(40)
        levels = self.levels()
        self.assertEqual(levels["zip_complete", "zip"], "good")
        self.assertEqual(levels["zip_contents_loaded", "zip"], "bad")

    def test_record_that_does_not_name_its_file_is_reported(self) -> None:
        intake = self.run_.engine.take(
            Batch(
                "worker",
                (Record("1", 0, {"stage": "QUARANTINED", "file": "f"}),),
            )
        )
        self.assertEqual(dict(intake.unnamed), {"file_loader.rejected": 1})

    def test_late_record_takes_a_finding_back(self) -> None:
        self.run_.tell(landed(0, "f", "incoming/a.csv"))
        self.assertEqual(self.run_.read_until(30)[0].level, "bad")
        self.run_.tell(loaded(5, "f", 1))
        found = {item.rule: item for item in self.run_.engine.check()}
        self.assertEqual(found["reached_the_end"].level, "good")
        self.assertTrue(found["reached_the_end"].recovered)
        self.assertEqual(found["reached_the_end"].at_ms, 5 * MINUTE)

    def test_deadline_itself_is_still_in_time(self) -> None:
        self.run_.tell(landed(0, "f", "incoming/a.csv"), loaded(20, "f", 1))
        levels = [item.level for item in self.run_.read_until(21)]
        self.assertEqual(levels, ["good", "good"])

    def test_link_that_arrives_last_is_still_used(self) -> None:
        self.run_.tell(unpacked(2, "zip", 1))
        self.run_.read_until(10)
        self.assertEqual(self.levels()["zip_complete", "zip"], "bad")
        self.run_.tell(
            stage(11, "CHILD_WRITTEN", "zip", key="incoming/_x/1.csv")
        )
        self.run_.read_until(12)
        self.assertEqual(self.levels()["zip_complete", "zip"], "good")

    def test_forgotten_work_is_not_judged_again(self) -> None:
        self.run_.tell(landed(0, "f", "incoming/a.csv"))
        self.run_.read_until(30)
        self.run_.tell(stage(6000, "QUARANTINED", "f"))
        self.run_.read_until(6000)
        self.run_.engine.forget(180 * MINUTE)
        self.run_.tell(loaded(6001, "f", 1))
        rules = {item.rule for item in self.run_.read_until(6001)}
        self.assertEqual(rules, {"not_rejected", "has_rows"})

    def test_random_records_in_any_order_agree(self) -> None:
        for seed in range(300):
            records = random_records(random.Random(seed))
            expected = Run(self, self.definition)
            expected.tell(*records)
            expected.read_until(200)

            with self.subTest(seed=seed):
                self.assertEqual(
                    shuffled_run(
                        self, self.definition, records, 200, seed
                    ).answers(),
                    expected.answers(),
                )

    def test_any_order_and_repeats_give_the_same_answers(self) -> None:
        records = (
            *ZIP,
            landed(0, "late", "incoming/small/late.csv"),
            loaded(25, "late", 2000),
            landed(4, "bad", "incoming/bad.csv"),
            stage(5, "QUARANTINED", "bad"),
            loaded(50, "bad", 0),
        )
        expected = Run(self, self.definition)
        expected.tell(*records)
        expected.read_until(100)
        self.assertGreater(len(expected.answers()), 10)

        for seed in range(150):
            with self.subTest(seed=seed):
                self.assertEqual(
                    shuffled_run(
                        self, self.definition, records, 100, seed
                    ).answers(),
                    expected.answers(),
                )


if __name__ == "__main__":
    unittest.main()
