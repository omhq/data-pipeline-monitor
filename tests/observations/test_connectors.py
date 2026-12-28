import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

from collector.connectors.base import Connector
from collector.definition import feeds, plan, resolve_sources, validate
from collector.execution import CollectionError, Deadline
from collector.poll import poll
from collector.reader import ConnectorReader
from collector.registered import CONNECTORS
from collector.registry import ConnectorRegistry
from observations import store
from observations.configuration import (
    InvalidConfiguration,
    fields,
    fingerprint,
)
from observations.models import Event, Page, Source
from observations.subscriptions import parse
from tests.investigator.test_executor import CONFIG


class FixtureConnector(Connector):
    name = "fixture_events"

    def __init__(self, configuration: dict[str, Any]) -> None:
        self.allowed = configuration["fixture_endpoints"]
        self.requests: list[tuple[str, int, int, str | None]] = []

    @classmethod
    def validate_definition(cls, value: object) -> dict[str, Any]:
        definition = fields(value, {"connector", "endpoint", "stream"})

        if definition["connector"] != cls.name or any(
            type(definition[key]) is not str or not definition[key]
            for key in ("endpoint", "stream")
        ):
            raise InvalidConfiguration("Invalid fixture source")

        return definition.copy()

    def resolve(self, definition: dict[str, Any]) -> Source:
        definition = self.validate_definition(definition)
        source = Source(
            fingerprint(definition),
            self.name,
            "fixture",
            "",
            definition["endpoint"],
            {"stream": definition["stream"]},
        )
        self.authorize(source)
        return source

    def authorize(self, source: Source) -> None:
        definition = self.validate_definition(
            {
                "connector": source.connector,
                "endpoint": source.location,
                "stream": source.options.get("stream"),
            }
        )

        if (
            source.location not in self.allowed
            or source.account != "fixture"
            or source.region != ""
            or source.key != fingerprint(definition)
            or set(source.options) != {"stream"}
        ):
            raise CollectionError("resource_not_allowed")

    def _read(
        self,
        source: Source,
        start: int,
        end: int,
        token: str | None,
        deadline: Deadline,
    ) -> Page:
        self.requests.append((source.key, start, end, token))
        return Page((Event("native-id", end - 1, {"event": "arrived"}),), None)


class ConnectorContractTests(unittest.TestCase):
    def test_connector_configuration_is_isolated_from_other_services(
        self,
    ) -> None:
        cloudwatch = CONNECTORS.configure(
            {**CONFIG, "cloudtrail_resource_names": "unrelated setting"}
        )
        logs = cloudwatch.resolve(
            {
                "connector": "cloudwatch_logs",
                "region": CONFIG["region"],
                "location": CONFIG["log_group"],
            }
        )
        self.assertEqual(logs.location, CONFIG["log_group"])
        cloudtrail = CONNECTORS.configure(
            {
                **CONFIG,
                "log_group": None,
                "collection_log_groups": None,
                "cloudtrail_resource_names": ["loader"],
                "tool_packages": ["hermes-cloudtrail"],
            }
        )
        history = cloudtrail.resolve(
            {
                "connector": "cloudtrail",
                "region": CONFIG["region"],
                "location": "loader",
            }
        )
        self.assertEqual(history.location, "loader")

    def test_third_connector_uses_unchanged_planner_reader_and_store(
        self,
    ) -> None:
        registry = ConnectorRegistry(FixtureConnector)
        configured = registry.configure({"fixture_endpoints": ["example"]})
        raw = {
            "connector": "fixture_events",
            "endpoint": "example",
            "stream": "orders",
        }
        catalog = validate(
            {
                "version": 2,
                "sources": {
                    "first": raw,
                    "alias": dict(raw),
                    "other": {**raw, "stream": "payments"},
                },
            },
            registry=registry,
        )
        sources = resolve_sources(catalog, configured)
        consumer = parse(
            {
                "id": "test",
                "enabled": True,
                "subscriptions": {
                    alias: {
                        "poll_interval": "15s",
                        "initial_lookback": "1m",
                        "overlap": "0s",
                    }
                    for alias in sources
                },
            }
        )
        compiled = json.loads(json.dumps(plan(sources, (consumer,))))
        self.assertEqual(len(feeds(compiled)), 2)
        self.assertEqual(sources["first"].key, sources["alias"].key)
        self.assertNotEqual(sources["first"].key, sources["other"].key)
        audit = Mock()
        reader = ConnectorReader(configured, audit)

        with tempfile.TemporaryDirectory() as directory:
            database = store.connect(Path(directory) / "events.sqlite3")
            self.addCleanup(database.close)
            result = poll(compiled, database, 1000, reader)
            self.assertEqual(
                {item["status"] for item in result.values()}, {"ready"}
            )
            self.assertEqual(
                database.execute("SELECT COUNT(*) FROM events").fetchone()[0],
                2,
            )

        connector = configured.get("fixture_events")
        self.assertIsInstance(connector, FixtureConnector)
        assert isinstance(connector, FixtureConnector)
        self.assertEqual(len(connector.requests), 2)
        self.assertEqual(
            [call.args[0]["status"] for call in audit.write.call_args_list],
            ["collection_read", "collection_completed"] * 2,
        )
        self.assertNotIn("arrived", str(audit.mock_calls))

    def test_unknown_duplicate_and_incomplete_connectors_are_rejected(
        self,
    ) -> None:
        with self.assertRaises(InvalidConfiguration):
            ConnectorRegistry(FixtureConnector, FixtureConnector)

        with self.assertRaises(InvalidConfiguration):
            ConnectorRegistry(Connector)

        with self.assertRaises(InvalidConfiguration):
            CONNECTORS.validate({"connector": "unregistered"})

        with self.assertRaises(InvalidConfiguration):
            CONNECTORS.validate(
                {
                    "connector": "cloudwatch_logs",
                    "region": CONFIG["region"],
                    "location": CONFIG["log_group"],
                    "endpoint": "unexpected",
                }
            )

    def test_aws_scope_is_rechecked_before_every_read(self) -> None:
        configured = CONNECTORS.configure(CONFIG)
        source = configured.resolve(
            {
                "connector": "cloudwatch_logs",
                "region": CONFIG["region"],
                "location": CONFIG["log_group"],
            }
        )
        connector = configured.get(source.connector)
        connector_read = Mock(return_value=Page((), None))
        audit = Mock()
        reader = ConnectorReader(configured, audit)

        with patch.object(connector, "_read", connector_read):
            for invalid in (
                replace(source, account="999999999999"),
                replace(source, region="us-west-2"),
                replace(source, location="/other"),
                replace(source, key="f" * 64),
                replace(source, options={"filter": "hidden"}),
            ):
                with self.subTest(source=invalid):
                    with self.assertRaises(CollectionError):
                        reader.read(invalid, 1, 2, None)

            reader.read(source, 1, 2, None)

        connector_read.assert_called_once()
        self.assertEqual(
            sum(
                call.args[0]["status"] == "collection_failed"
                for call in audit.write.call_args_list
            ),
            5,
        )

    def test_shared_deadline_and_request_bounds_apply_before_provider_read(
        self,
    ) -> None:
        configured = ConnectorRegistry(FixtureConnector).configure(
            {"fixture_endpoints": ["example"]}
        )
        source = configured.resolve(
            {
                "connector": "fixture_events",
                "endpoint": "example",
                "stream": "orders",
            }
        )
        reader = ConnectorReader(configured, Mock())

        for start, end, token in ((-1, 2, None), (2, 1, None), (1, 2, "")):
            with self.assertRaisesRegex(
                CollectionError, "invalid_collection_request"
            ):
                reader.read(source, start, end, token)

        reader.deadline = Deadline(-1)

        with self.assertRaisesRegex(CollectionError, "execution_timeout"):
            reader.read(source, 1, 2, None)

        connector = configured.get(source.connector)
        assert isinstance(connector, FixtureConnector)
        self.assertEqual(connector.requests, [])
