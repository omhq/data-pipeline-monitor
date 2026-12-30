import copy
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

from collector.collection import collect_source
from collector.definition import feeds, plan, resolve_sources, validate
from collector.execution import CollectionError
from collector.poll import poll
from collector.registered import CONNECTORS
from legacy_monitor import pool
from legacy_monitor.log_rules.consumer import consume
from observations import store
from observations.models import Event, Page
from observations.query import event_presence
from observations.subscriptions import manifest
from tests.investigator.test_executor import CONFIG
from tests.investigator.test_observation_rules import definition


class SharedCollectionTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.path = self.root / "observations.sqlite3"
        self.database = store.connect(self.path)
        self.addCleanup(self.database.close)
        self.events = pool.connect(self.root / pool.FILENAME)
        self.addCleanup(self.events.close)
        self.catalog = {
            "version": 2,
            "sources": {
                "processor_logs": {
                    "connector": "cloudwatch_logs",
                    "region": CONFIG["region"],
                    "location": CONFIG["log_group"],
                }
            },
        }
        self.rules = definition()
        self.compiled = plan(
            resolve_sources(self.catalog, CONNECTORS.configure(CONFIG)),
            (manifest(self.rules),),
        )
        self.feed = feeds(self.compiled)[0]
        self.reader = Mock()
        self.reader.read.return_value = Page((), None)

    def event(self, identifier: str, message: str, at: int = 999000) -> Event:
        return Event(
            identifier,
            at,
            {
                "eventId": identifier,
                "timestamp": at,
                "logStreamName": "loader",
                "message": message,
            },
        )

    def collect(self, now: int = 1000) -> dict[str, object]:
        return collect_source(self.database, self.feed, self.reader, now)

    def test_aliases_and_consumers_share_one_plan_and_fetch(self) -> None:
        self.catalog["sources"]["same_logs"] = copy.deepcopy(
            self.catalog["sources"]["processor_logs"]
        )
        second = copy.deepcopy(self.rules)
        second["consumer"] = {
            "id": "another_consumer",
            "enabled": True,
            "subscriptions": {
                "same_logs": {
                    "poll_interval": "30s",
                    "initial_lookback": "1h",
                    "overlap": "10m",
                }
            },
        }
        compiled = plan(
            resolve_sources(self.catalog, CONNECTORS.configure(CONFIG)),
            (
                manifest(self.rules),
                manifest(second),
            ),
        )
        feed = feeds(compiled)[0]
        self.assertEqual(len(feeds(compiled)), 1)
        self.assertEqual(
            (feed.interval, feed.lookback, feed.overlap), (30, 3600, 600)
        )
        self.assertEqual(set(feed.aliases), {"processor_logs", "same_logs"})
        poll(compiled, self.database, 1000, self.reader)
        self.reader.read.assert_called_once()
        self.assertEqual(
            compiled["consumers"]["log_rules"]["processor_logs"],
            compiled["consumers"]["another_consumer"]["same_logs"],
        )

    def test_successful_events_are_saved_and_consumers_replay_without_reads(
        self,
    ) -> None:
        self.reader.read.return_value = Page(
            (
                self.event("success", "success"),
                self.event("failure", "JDBC timed out"),
            ),
            None,
        )
        self.collect()
        self.assertEqual(
            self.database.execute("SELECT COUNT(*) FROM events").fetchone()[0],
            2,
        )
        self.assertEqual(
            self.events.execute("SELECT COUNT(*) FROM events").fetchone()[0],
            0,
        )
        result = consume(
            self.rules, self.compiled, self.database, self.events, 1000
        )
        self.assertEqual(result["records_processed"], 2)
        self.assertEqual(
            self.events.execute("SELECT COUNT(*) FROM events").fetchone()[0],
            1,
        )
        changed = copy.deepcopy(self.rules)
        changed["pipelines"]["synthetic_loader"]["problems"][
            "connection_failure"
        ]["match"] = {"contains": "success"}
        with self.assertRaises(ValueError):
            consume(changed, self.compiled, self.database, self.events, 1001)

        changed_plan = plan(
            resolve_sources(self.catalog, CONNECTORS.configure(CONFIG)),
            (manifest(changed),),
        )
        consume(changed, changed_plan, self.database, self.events, 1001)
        self.assertEqual(
            self.events.execute("SELECT COUNT(*) FROM events").fetchone()[0],
            2,
        )
        self.reader.read.assert_called_once()
        consume(changed, changed_plan, self.database, self.events, 1002)
        self.assertEqual(
            self.events.execute("SELECT COUNT(*) FROM events").fetchone()[0],
            2,
        )

    def test_partial_pages_do_not_claim_absence_and_resume_fixed_window(
        self,
    ) -> None:
        self.reader.read.side_effect = [
            Page((), str(index)) for index in range(5)
        ]
        self.collect()
        self.assertEqual(
            store.coverage(
                self.database, self.feed.source.key, 900000, 999000
            )["status"],
            "partial",
        )
        self.reader.read.side_effect = None
        self.reader.read.return_value = Page((), None)
        self.collect(1015)
        self.assertEqual(
            self.reader.read.call_args_list[5].args[1:], (880000, 1000000, "4")
        )
        self.assertEqual(
            store.coverage(
                self.database, self.feed.source.key, 900000, 999000
            )["status"],
            "complete",
        )

    def test_failure_does_not_advance_or_echo_provider_error(self) -> None:
        self.reader.read.side_effect = RuntimeError("private provider body")
        result = self.collect()
        self.assertEqual(result["cursor_ms"], 880000)
        self.assertEqual(result["last_error"], "RuntimeError")
        self.assertEqual(
            self.database.execute("SELECT COUNT(*) FROM coverage").fetchone()[
                0
            ],
            0,
        )

    def test_throttled_pagination_keeps_the_committed_page_token(self) -> None:
        self.reader.read.side_effect = [
            Page((), "next"),
            CollectionError("throttled", resume=True),
        ]
        result = self.collect()
        self.assertEqual(result["continuation"], "next")
        self.reader.read.side_effect = None
        self.reader.read.return_value = Page((), None)
        self.collect(1015)
        self.assertEqual(self.reader.read.call_args_list[2].args[-1], "next")

    def test_late_arrivals_are_deduplicated_but_reach_consumer(self) -> None:
        first = self.event("one", "success")
        self.reader.read.return_value = Page((first,), None)
        self.collect()
        consume(self.rules, self.compiled, self.database, self.events, 1000)
        second = self.event("two", "JDBC timed out", 999001)
        self.reader.read.return_value = Page((first, second), None)
        self.collect(1120)
        consume(self.rules, self.compiled, self.database, self.events, 1120)
        self.assertEqual(
            self.database.execute("SELECT COUNT(*) FROM events").fetchone()[0],
            2,
        )
        self.assertEqual(
            self.events.execute("SELECT COUNT(*) FROM events").fetchone()[0],
            1,
        )

    def test_event_identity_conflict_rolls_back_page(self) -> None:
        self.reader.read.return_value = Page(
            (self.event("one", "original"),), None
        )
        self.collect()
        self.reader.read.return_value = Page(
            (self.event("two", "new"), self.event("one", "changed")), None
        )
        result = self.collect(1120)
        self.assertEqual(result["last_error"], "event_identity_conflict")
        self.assertEqual(
            self.database.execute("SELECT COUNT(*) FROM events").fetchone()[0],
            1,
        )
        self.assertEqual(result["cursor_ms"], 1000000)

    def test_consumer_failure_does_not_block_collection_or_another_consumer(
        self,
    ) -> None:
        self.reader.read.return_value = Page(
            (self.event("one", "JDBC timed out"),), None
        )
        self.collect()
        with patch(
            "legacy_monitor.log_rules.consumer.Matcher",
            side_effect=RuntimeError("bad consumer"),
        ):
            failed = consume(
                self.rules, self.compiled, self.database, self.events, 1000
            )
        self.assertEqual(failed["status"], "failed")
        other = copy.deepcopy(self.rules)
        other["consumer"]["id"] = "independent"
        compiled = plan(
            resolve_sources(self.catalog, CONNECTORS.configure(CONFIG)),
            (manifest(self.rules), manifest(other)),
        )
        consume(other, compiled, self.database, self.events, 1000)
        self.collect(1120)
        self.assertEqual(self.reader.read.call_count, 2)
        self.assertEqual(
            self.events.execute("SELECT COUNT(*) FROM events").fetchone()[0],
            1,
        )
        position = self.database.execute(
            "SELECT sequence FROM consumer_progress "
            "WHERE consumer_id = 'log_rules'"
        ).fetchone()[0]
        self.assertEqual(position, 0)

    def test_capacity_failure_never_advances_ingestion(self) -> None:
        self.reader.read.return_value = Page(
            (self.event("one", "data"),), None
        )
        with patch.object(store, "MAX_EVENTS", 0):
            result = self.collect()
        self.assertEqual(
            result["last_error"], "observation_capacity_exhausted"
        )
        self.assertEqual(result["cursor_ms"], 880000)

    def test_settled_absence_requires_later_coverage_of_each_range(
        self,
    ) -> None:
        self.collect()
        arguments = (
            self.path,
            self.feed.source.key,
            900000,
            990000,
            "run_id",
            "delivery",
            "event",
            "started",
            60,
        )
        self.assertEqual(event_presence(*arguments)["exists"], None)
        self.collect(1120)
        self.assertEqual(event_presence(*arguments)["exists"], False)
        self.reader.read.return_value = Page(
            (
                self.event(
                    "one",
                    json.dumps({"run_id": "delivery", "event": "started"}),
                    950000,
                ),
            ),
            None,
        )
        self.collect(1240)
        result = event_presence(*arguments)
        self.assertTrue(result["exists"])
        self.assertEqual(result["event_id"], "one")
        with closing(store.connect(self.path, readonly=True)) as database:
            with self.assertRaises(sqlite3.OperationalError):
                database.execute("DELETE FROM events")

    def test_retention_gap_is_unknown_and_leaves_coverage_partial(
        self,
    ) -> None:
        self.collect()
        with self.database:
            self.database.execute(
                "UPDATE sources SET retained_since_ms = 950000"
            )
        self.assertEqual(
            store.coverage(
                self.database, self.feed.source.key, 900000, 990000
            )["status"],
            "partial",
        )

    def test_catalog_cannot_expand_aws_access(self) -> None:
        self.catalog["sources"]["processor_logs"]["location"] = "/other/group"
        with self.assertRaises(CollectionError):
            validate(self.catalog, CONFIG)
