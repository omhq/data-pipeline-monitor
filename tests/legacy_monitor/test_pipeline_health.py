import copy
import json
import tempfile
import unittest
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

from collector.execution import CollectionError, Deadline
from evals.pipeline_fixtures import PipelineFixture
from legacy_monitor import pool
from legacy_monitor.pipeline_health import cli
from legacy_monitor.pipeline_health.definition import parse
from legacy_monitor.pipeline_health.evaluator import (
    DeliveryChecks,
    first_watched,
)
from legacy_monitor.pipeline_health.evidence import EvidenceUnavailable
from legacy_monitor.pipeline_health.history import History
from legacy_monitor.pipeline_health.reader import HostReader
from observations.configuration import InvalidConfiguration

from .support import CONFIG, FakeReader, documented_definitions, listing

KEY = "output/orders/2026-10-30.json"


class EngineCase(unittest.TestCase):
    """Runs the scheduled job against in-memory evidence."""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.now = int(datetime(2026, 10, 30, 9, 20, tzinfo=UTC).timestamp())
        self.examples = documented_definitions()
        self.definition = self.examples[0]
        self.history = History(self.root / "checks.sqlite3")
        self.events = pool.connect(self.root / pool.FILENAME)
        self.addCleanup(self.events.close)
        self.reader = FakeReader()
        self.use(self.definition)

    def use(
        self,
        definition: dict[str, Any],
        config: dict[str, Any] = CONFIG,
    ) -> None:
        self.checks = DeliveryChecks(parse(definition), config)

    def tick(self) -> dict[str, Any]:
        return cli.tick(
            self.checks,
            self.history,
            self.events,
            self.reader,
            lambda: self.now,
        )

    def check(self, occurrence: str = "2026-10-30T09:00:00Z") -> Any:
        pipeline = next(iter(self.checks.pipelines.values()))
        return self.checks.check(
            pipeline,
            pipeline.expectations[0],
            pipeline.occurrence(occurrence),
            self.reader,
            self.now,
        )

    def saved(self) -> list[pool.MonitorEvent]:
        return [
            item.event for item in pool.read_after(self.events, 0, 0, 1000)
        ]


class DeliveryCheckTests(EngineCase):
    def test_deadline_must_pass_before_evidence_is_read(self) -> None:
        self.now -= 15 * 60
        self.assertEqual(self.check()["status"], "pending")
        self.assertEqual(self.reader.prefixes, [])

    def test_only_complete_evidence_establishes_absence(self) -> None:
        neighbor = listing(KEY, (KEY + ".backup",))
        partial = listing(KEY, complete=False)

        for response, status in (
            (neighbor, "fail"),
            (listing(KEY, (KEY,)), "pass"),
            (listing(KEY, (KEY,), complete=False), "pass"),
            (partial, "unknown"),
            ({"Contents": []}, "unknown"),
            ({**listing(KEY), "Name": "other-bucket"}, "unknown"),
            ({**listing(KEY), "NextContinuationToken": "x"}, "unknown"),
            (listing(KEY, ("output/unrelated.json",)), "unknown"),
        ):
            with self.subTest(status=status, response=response):
                self.reader.respond = Mock(return_value=response)
                self.assertEqual(self.check()["status"], status)

        self.reader.respond = Mock(side_effect=EvidenceUnavailable("denied"))
        self.assertEqual(self.check()["status"], "unknown")
        self.assertEqual(set(self.reader.prefixes), {KEY})

    def test_missing_then_late_delivery_emits_bad_then_good(self) -> None:
        self.assertEqual(self.tick()["events_emitted"], 1)
        self.now += 60
        self.assertEqual(self.tick()["events_emitted"], 0)
        self.now += 60
        self.reader.respond = lambda prefix: listing(prefix, (prefix,))
        self.assertEqual(self.tick()["events_emitted"], 1)
        self.now += 60
        self.assertEqual(self.tick()["checks_completed"], 0)

        bad, good = self.saved()
        self.assertEqual((bad.level, good.level), ("bad", "good"))
        self.assertEqual(bad.subject, "daily_orders")
        self.assertTrue(good.details["recovered"])
        self.assertIn("arrived late", good.summary)
        self.assertEqual(
            bad.investigation,
            self.definition["pipelines"]["daily_orders"]["investigation"],
        )
        history = self.history.read(bad.details["result"]["check_id"])
        self.assertEqual(
            [item["status"] for item in history["observations"]],
            ["pass", "fail", "fail"],
        )
        self.assertEqual(history["recovered_at"], self.now - 60)

    def test_healthy_and_unconfirmed_deliveries_are_events_too(self) -> None:
        self.reader.respond = Mock(side_effect=EvidenceUnavailable("denied"))
        self.tick()
        self.now += 60
        self.reader.respond = lambda prefix: listing(prefix, (prefix,))
        self.tick()
        self.assertEqual(
            [event.level for event in self.saved()], ["warning", "good"]
        )
        self.assertFalse(self.saved()[1].details["recovered"])

    def test_event_survives_a_failed_history_write_without_duplicates(
        self,
    ) -> None:
        with patch.object(self.history, "save", side_effect=RuntimeError):
            self.assertEqual(self.tick()["check_errors"], 1)

        self.tick()
        self.assertEqual(len(self.saved()), 1)

    def test_investigation_context_is_optional(self) -> None:
        definition = copy.deepcopy(self.definition)
        del definition["pipelines"]["daily_orders"]["investigation"]
        self.use(definition)
        self.tick()
        self.assertIsNone(self.saved()[0].investigation)

    def test_ticks_are_bounded_without_starving_pipelines(self) -> None:
        pipeline = self.definition["pipelines"]["daily_orders"]
        self.use(
            {
                **self.definition,
                "pipelines": {
                    f"pipeline_{index}": pipeline for index in range(8)
                },
            }
        )

        for _ in range(8):
            before = len(self.reader.prefixes)
            self.tick()
            self.assertLessEqual(len(self.reader.prefixes) - before, 8)
            self.now += 15

        self.assertEqual(
            {event.subject for event in self.saved()},
            {f"pipeline_{index}" for index in range(8)},
        )

    def test_catchup_is_bounded_and_failures_wait_before_rechecking(
        self,
    ) -> None:
        self.use(self.examples[1])
        self.now = int(datetime(2026, 10, 30, 9, 26, tzinfo=UTC).timestamp())
        self.assertEqual(self.tick()["checks_completed"], 8)
        self.assertEqual(self.tick()["checks_completed"], 8)
        self.assertEqual(len(set(self.reader.prefixes)), 16)

    def test_time_budget_stops_a_tick(self) -> None:
        with patch.object(cli.time, "monotonic", side_effect=[100.0, 126.0]):
            self.assertEqual(self.tick()["checks_completed"], 0)

        self.assertEqual(self.reader.prefixes, [])

    def test_changed_sources_have_independent_history(self) -> None:
        self.tick()
        original = self.saved()[0].details["result"]["check_id"]

        for changed in (
            {"account_id": "222222222222"},
            {"region": "us-west-2"},
            {"bucket": "another-example-bucket"},
        ):
            config = {**CONFIG, **changed}
            config["health_resources"] = {
                name: {
                    **profile,
                    "bucket": config["bucket"],
                    "region": config["region"],
                }
                for name, profile in CONFIG["health_resources"].items()
            }
            self.use(self.definition, config)
            self.assertNotEqual(self.check()["check_id"], original)
            self.assertEqual(self.history.states(self.checks.scopes), {})

    def test_deliveries_before_the_pipeline_was_added_are_skipped(
        self,
    ) -> None:
        names = tuple(self.checks.pipelines)
        since = self.history.watch(names, self.now)
        self.assertEqual(self.history.watch(names, self.now + 60), since)

        for name, pipeline in self.checks.pipelines.items():
            first = first_watched(pipeline, since[name])
            self.assertLessEqual(first, self.now)
            self.assertGreater(
                first, self.now - pipeline.schedule.period_seconds - 1
            )

        due = self.checks.due({}, self.now, since)
        self.assertLessEqual(len(due), len(self.checks.due({}, self.now)))
        self.history.watch((), self.now + 60)
        self.assertEqual(
            self.history.watch(names, self.now + 90)[names[0]], self.now + 90
        )

    def test_expectations_have_independent_identities(self) -> None:
        definition = copy.deepcopy(self.definition)
        expect = definition["pipelines"]["daily_orders"]["expect"]
        expect["other_delivery"] = expect["output_arrived"]
        self.use(definition)
        due = self.checks.due({}, self.now)
        self.assertEqual(len(due), 2)
        self.assertNotEqual(
            self.checks.identifier(*due[0]), self.checks.identifier(*due[1])
        )

    def test_real_pipeline_output_for_each_timestamp_format(self) -> None:
        for suffix, timestamp_format in (
            ("Z", "utc_seconds"),
            (".000Z", "utc_milliseconds"),
        ):
            with self.subTest(timestamp_format=timestamp_format):
                fixture = PipelineFixture()
                produced = fixture.produce(
                    occurrence="2026-10-30T09:00:00" + suffix
                )
                definition = copy.deepcopy(self.examples[1])
                definition["pipelines"]["synthetic_loader"]["identity"][
                    "timestamp_format"
                ] = timestamp_format
                self.use(definition)
                self.reader.respond = lambda prefix, saved=fixture.objects: (
                    listing(
                        prefix,
                        tuple(key for key in saved if key.startswith(prefix)),
                    )
                )
                missing = self.check("2026-10-30T09:00:00Z")
                self.assertEqual(missing["status"], "fail")
                self.assertEqual(missing["delivery_id"], produced["run_id"])
                fixture.process([fixture.message(produced["input_key"])])
                present = self.check("2026-10-30T09:00:00Z")
                self.assertEqual(present["status"], "pass")

    def test_invalid_definitions_are_rejected(self) -> None:
        for field in (
            "identity",
            "expect",
            "schedule",
            "investigation",
        ):
            invalid = copy.deepcopy(self.definition)
            invalid["pipelines"]["daily_orders"][field] = "unsupported"

            with self.subTest(field=field):
                with self.assertRaises(InvalidConfiguration):
                    parse(invalid)

        ambiguous = copy.deepcopy(self.examples[1])
        ambiguous["pipelines"]["synthetic_loader"]["identity"] = {
            "kind": "date"
        }

        with self.assertRaises(InvalidConfiguration):
            parse(ambiguous)

        unapproved = copy.deepcopy(self.definition)
        unapproved["pipelines"]["daily_orders"]["expect"]["output_arrived"][
            "folder"
        ] = "unapproved"

        with self.assertRaises(InvalidConfiguration):
            self.use(unapproved)

    def test_saved_results_always_show_explicit_utc_times(self) -> None:
        self.tick()
        identifier = self.saved()[0].details["result"]["check_id"]

        with closing(self.history.connect()) as database, database:
            stored = json.loads(
                database.execute("SELECT result FROM observations").fetchone()[
                    0
                ]
            )
            stored.pop("timing")
            database.execute(
                "UPDATE observations SET result = ?", (json.dumps(stored),)
            )

        history = self.history.read(identifier)
        self.assertEqual(
            history["observations"][0]["timing"],
            {
                "scheduled_at_utc": "2026-10-30T09:00:00Z",
                "deadline_utc": "2026-10-30T09:10:00Z",
                "observed_at_utc": "2026-10-30T09:20:00Z",
            },
        )
        self.assertEqual(
            history["first_failure_at_utc"], "2026-10-30T09:20:00Z"
        )


class HostReaderTests(unittest.TestCase):
    def test_listing_is_bounded_and_failures_are_unavailable(self) -> None:
        client = Mock()
        client.identity.account_id = CONFIG["account_id"]
        client.call.return_value = listing(KEY)
        reader = HostReader(client, Path("unused"), Deadline(5))
        self.assertEqual(
            reader.list_objects(CONFIG["bucket"], KEY), listing(KEY)
        )
        service, operation, arguments = client.call.call_args.args[:3]
        self.assertEqual((service, operation), ("s3api", "list-objects-v2"))
        self.assertIn("--expected-bucket-owner", arguments)
        client.call.side_effect = CollectionError("access_denied")

        with self.assertRaisesRegex(EvidenceUnavailable, "access_denied"):
            reader.list_objects(CONFIG["bucket"], KEY)

    def test_downloads_are_bounded_and_failures_are_unavailable(self) -> None:
        def download(*call: Any) -> dict[str, Any]:
            Path(call[2][-1]).write_bytes(b"12345")
            return {"ContentLength": 5}

        client = Mock()
        client.identity.account_id = CONFIG["account_id"]
        client.call.side_effect = download
        reader = HostReader(client, Path("unused"), Deadline(5))
        self.assertEqual(reader.read_object("bucket", KEY, 5), b"12345")
        service, operation, arguments = client.call.call_args.args[:3]
        self.assertEqual((service, operation), ("s3api", "get-object"))
        self.assertIn("--expected-bucket-owner", arguments)
        self.assertFalse(Path(arguments[-1]).exists())

        with self.assertRaisesRegex(EvidenceUnavailable, "too_large"):
            reader.read_object("bucket", KEY, 4)

        client.call.side_effect = CollectionError("access_denied")

        with self.assertRaisesRegex(EvidenceUnavailable, "access_denied"):
            reader.read_object("bucket", KEY, 5)


if __name__ == "__main__":
    unittest.main()
