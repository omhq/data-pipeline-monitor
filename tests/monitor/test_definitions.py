import unittest

from observations.configuration import InvalidConfiguration

from .support import MonitorTestCase, jobs


class DefinitionsTests(MonitorTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.start()

    def test_a_draft_changes_nothing_until_it_is_published(self) -> None:
        self.publish("jobs", jobs())
        self.definitions.save_draft("jobs", jobs(within="2s"))
        self.assertEqual(self.definitions.live()["jobs"].yaml, jobs())
        self.assertEqual(self.definitions.show("jobs")["showing"], "draft")
        self.assertEqual(
            self.definitions.publish("jobs"), {"name": "jobs", "live": 2}
        )
        self.assertIsNone(self.definitions.draft("jobs"))
        self.assertEqual(
            self.definitions.live()["jobs"].yaml, jobs(within="2s")
        )

    def test_a_draft_with_a_mistake_is_kept_but_not_published(self) -> None:
        wrong = jobs(expect="finished")
        answer = self.definitions.save_draft("jobs", wrong)
        self.assertFalse(answer["valid"])
        self.assertIn("finished is not defined", answer["problem"])

        with self.assertRaisesRegex(InvalidConfiguration, "finished"):
            self.definitions.publish("jobs")

        self.assertEqual(self.definitions.live(), {})
        self.assertEqual(self.definitions.draft("jobs"), wrong)

    def test_a_draft_can_be_thrown_away(self) -> None:
        self.publish("jobs", jobs())
        self.definitions.save_draft("jobs", jobs(within="2s"))
        self.definitions.discard("jobs")
        self.assertEqual(self.definitions.live()["jobs"].number, 1)

        with self.assertRaisesRegex(InvalidConfiguration, "no draft"):
            self.definitions.discard("jobs")

    def test_an_earlier_version_can_be_made_live_again(self) -> None:
        self.publish("jobs", jobs())
        self.publish("jobs", jobs(within="2s"))
        self.definitions.publish("jobs", 1)
        self.assertEqual(self.definitions.live()["jobs"].number, 1)
        self.definitions.stop("jobs")
        self.assertEqual(
            self.definitions.overview(),
            [
                {
                    "name": "jobs",
                    "live": None,
                    "draft": False,
                    "versions": [1, 2],
                }
            ],
        )

    def test_what_is_not_there_is_explained(self) -> None:
        for step, message in (
            (lambda: self.definitions.publish("jobs"), "has no draft"),
            (lambda: self.definitions.publish("jobs", 3), "no version 3"),
            (lambda: self.definitions.stop("jobs"), "is not live"),
            (lambda: self.definitions.show("jobs"), "Nothing is saved"),
            (
                lambda: self.definitions.save_draft("../jobs", jobs()),
                "identifier",
            ),
            (lambda: self.definitions.save_draft("jobs", "- a"), "mapping"),
        ):
            with self.assertRaisesRegex(InvalidConfiguration, message):
                step()


if __name__ == "__main__":
    unittest.main()
