import copy
import json
import re
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from typing import Any
from unittest.mock import patch

import yaml

from collector.definition import feeds
from investigator.runtime import monitor_state, reset_collector
from legacy_monitor import pool
from legacy_monitor.configurations import (
    COMPILED_FILENAMES,
    LOG_RULES_FILENAME,
    PIPELINE_HEALTH_FILENAME,
    YAML_FILENAME,
)
from legacy_monitor.configure import TEMPLATES, configure
from legacy_monitor.definition import compile_definition
from legacy_monitor.log_rules.consumer import consume
from observations import store
from observations.configuration import InvalidConfiguration
from observations.models import Event
from observations.yaml import load_yaml

from .test_health_consumer import CONFIG

ROOT = Path(__file__).resolve().parents[2]


def documented_example() -> dict[str, Any]:
    """Load the guide's full example with an approved log group."""
    guide = (ROOT / "docs/OBSERVATION_CONFIG.md").read_text()
    block = re.search(r"```yaml\n(version:.*?)\n```", guide, re.S)
    assert block is not None
    value = yaml.safe_load(block[1])
    value["logs"]["processor_logs"]["location"] = CONFIG["log_group"]
    return value


class ConfigurationTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.operator = self.root / "operator"
        self.compiled = self.root / "compiled"
        self.state = self.root / "state"
        self.state.mkdir()
        self.operator.mkdir()
        self.example = documented_example()

    def configure(self, replacement: Path | None = None) -> dict[str, Any]:
        return configure(
            self.operator, TEMPLATES, CONFIG, self.compiled, replacement
        )

    def write(self, value: dict[str, Any]) -> bytes:
        payload = b"# Keep your comments\n" + yaml.safe_dump(value).encode()
        (self.operator / YAML_FILENAME).write_bytes(payload)
        return payload

    def read(self, filename: str) -> dict[str, Any]:
        return json.loads((self.compiled / filename).read_bytes())

    def test_first_start_installs_the_template_with_the_approved_log(
        self,
    ) -> None:
        self.configure()
        installed = load_yaml(self.operator / YAML_FILENAME)
        self.assertEqual(
            installed["logs"]["processor_logs"]["location"],
            CONFIG["log_group"],
        )
        self.assertEqual(
            {path.name for path in self.compiled.iterdir()},
            set(COMPILED_FILENAMES),
        )

    def test_one_file_feeds_every_job_and_is_left_untouched(self) -> None:
        original = self.write(self.example)
        collection = self.configure()
        self.assertEqual(
            (self.operator / YAML_FILENAME).read_bytes(), original
        )
        self.assertEqual(len(collection["feeds"]), 1)
        self.assertEqual(feeds(collection)[0].interval, 120)
        self.assertEqual(
            set(self.read(LOG_RULES_FILENAME)["pipelines"]), {"daily_orders"}
        )
        self.assertEqual(
            set(self.read(PIPELINE_HEALTH_FILENAME)["pipelines"]),
            {"daily_orders"},
        )

    def test_replacement_is_installed_only_when_valid(self) -> None:
        self.configure()
        before = (self.operator / YAML_FILENAME).read_bytes()
        replacement = self.root / "new.yaml"
        invalid = copy.deepcopy(self.example)
        invalid["pipelines"]["daily_orders"]["problems"][
            "database_connection_failure"
        ]["match"] = {"regex": "["}
        replacement.write_text(yaml.safe_dump(invalid))

        with self.assertRaises(RuntimeError):
            self.configure(replacement)

        self.assertEqual((self.operator / YAML_FILENAME).read_bytes(), before)
        payload = "# New\n" + yaml.safe_dump(self.example)
        replacement.write_text(payload)
        self.configure(replacement)
        self.assertEqual((self.operator / YAML_FILENAME).read_text(), payload)

    def test_mistakes_name_the_part_that_needs_fixing(self) -> None:
        pipeline = self.example["pipelines"]["daily_orders"]
        check = {"folder": "pipeline_output"}

        for change, message in (
            ({"expects": {}}, "daily_orders: Unknown settings: expects"),
            (
                {"expect": {"arrived": check}},
                "daily_orders: arrived: Missing settings: file",
            ),
            ({"grace_period": "9h"}, "daily_orders: grace_period: "),
            (
                {
                    "problems": {
                        "slow": {
                            "log": "other_logs",
                            "severity": "warning",
                            "match": {"contains": "slow"},
                        }
                    }
                },
                "daily_orders: log other_logs is not defined",
            ),
        ):
            with self.subTest(message=message):
                value = {
                    **self.example,
                    "pipelines": {"daily_orders": {**pipeline, **change}},
                }

                with self.assertRaisesRegex(InvalidConfiguration, message):
                    compile_definition(value)

        for incomplete in ({}, {"schedule": pipeline["schedule"]}):
            with self.assertRaisesRegex(InvalidConfiguration, "daily_orders"):
                compile_definition(
                    {**self.example, "pipelines": {"daily_orders": incomplete}}
                )

    def test_disabled_pipelines_are_checked_but_not_run(self) -> None:
        pipeline = self.example["pipelines"]["daily_orders"]
        pipeline["enabled"] = False
        self.write(self.example)
        self.assertEqual(self.configure()["feeds"], {})
        self.assertEqual(self.read(LOG_RULES_FILENAME)["pipelines"], {})
        self.assertEqual(self.read(PIPELINE_HEALTH_FILENAME)["pipelines"], {})
        pipeline["grace_period"] = "soon"

        with self.assertRaises(InvalidConfiguration):
            compile_definition(self.example)

    def test_pipelines_sharing_a_log_get_their_own_events(self) -> None:
        pipelines = self.example["pipelines"]
        pipelines["daily_orders"]["investigation"] = {"objective": "Orders"}
        pipelines["refunds"] = {
            "problems": copy.deepcopy(pipelines["daily_orders"]["problems"])
        }
        self.write(self.example)
        collection = self.configure()
        source = feeds(collection)[0].source
        record = {
            "eventId": "one",
            "timestamp": 999000,
            "message": "connection refused",
            "logStreamName": "stream",
        }

        with (
            closing(store.connect(self.state / store.FILENAME)) as saved,
            closing(pool.connect(self.state / pool.FILENAME)) as events,
        ):
            with saved:
                store.register(saved, source, 900000)
                store.append(
                    saved, source, (Event("one", 999000, record),), 1000
                )

            consume(
                self.read(LOG_RULES_FILENAME), collection, saved, events, 1000
            )
            found = {
                item.event.subject: item.event
                for item in pool.read_after(events, 0, 0, 10)
            }

        self.assertEqual(set(found), {"daily_orders", "refunds"})
        self.assertEqual(
            found["daily_orders"].investigation, {"objective": "Orders"}
        )
        self.assertIsNone(found["refunds"].investigation)

    def test_snapshot_and_restore_keep_the_yaml(self) -> None:
        self.configure()
        backup = self.root / "backup"
        restored = self.root / "restored"
        backup.mkdir()
        restored.mkdir()

        with (
            patch.object(monitor_state, "STATE", self.state),
            patch.object(monitor_state.os, "chown"),
        ):
            pool.connect(self.state / pool.FILENAME).close()
            monitor_state.snapshot(self.operator, backup)
            monitor_state.restore(restored, backup)

        self.assertTrue((backup / pool.FILENAME).is_file())
        self.assertEqual(
            (restored / YAML_FILENAME).read_bytes(),
            (self.operator / YAML_FILENAME).read_bytes(),
        )

    def prepare_reset(self) -> tuple[Path, Path]:
        stage = self.root / "stage"
        (stage / "findings").mkdir(parents=True)
        (stage / "compiled").mkdir()
        (self.operator / "findings").mkdir()
        self.compiled.mkdir()
        (self.operator / "findings/original.txt").write_text("old finding")
        (stage / "findings/new.txt").write_text("new finding")

        (self.operator / YAML_FILENAME).write_text("old YAML")
        (stage / YAML_FILENAME).write_text("new YAML")

        for filename in COMPILED_FILENAMES:
            (self.compiled / filename).write_text("old compiled")
            (stage / "compiled" / filename).write_text("new compiled")

        database = self.state / "observations.sqlite3"
        database.write_bytes(b"old observations")
        (stage / "observations.sqlite3").write_bytes(b"new observations")
        return stage, database

    def test_reset_replaces_the_yaml_and_compiled_files(
        self,
    ) -> None:
        stage, _ = self.prepare_reset()

        with (
            patch.object(reset_collector, "CONFIGURATION", self.compiled),
            patch.object(monitor_state, "STATE", self.state),
            patch.object(monitor_state.os, "chown"),
        ):
            archive = reset_collector.replace_state(
                self.operator, stage, 1000, False
            )

        self.assertEqual((archive / YAML_FILENAME).read_text(), "old YAML")
        self.assertEqual(
            (archive / "compiled" / PIPELINE_HEALTH_FILENAME).read_text(),
            "old compiled",
        )
        self.assertEqual(
            (self.operator / YAML_FILENAME).read_text(), "new YAML"
        )
        self.assertEqual(
            (self.compiled / PIPELINE_HEALTH_FILENAME).read_text(),
            "new compiled",
        )
        self.assertTrue((archive / "findings/original.txt").is_file())
        self.assertTrue((self.operator / "findings/new.txt").is_file())

    def test_failed_reset_restores_the_whole_configuration(
        self,
    ) -> None:
        stage, database = self.prepare_reset()
        original_install = reset_collector.install_bytes
        failed = False

        def fail_last_output(
            destination: Path, payload: bytes, mode: int = 0o644
        ) -> None:
            nonlocal failed

            if (
                not failed
                and destination == self.compiled / PIPELINE_HEALTH_FILENAME
            ):
                failed = True
                raise OSError("Simulated installation failure")

            original_install(destination, payload, mode)

        with (
            patch.object(reset_collector, "CONFIGURATION", self.compiled),
            patch.object(monitor_state, "STATE", self.state),
            patch.object(monitor_state.os, "chown"),
            patch.object(reset_collector, "install_bytes", fail_last_output),
            self.assertRaisesRegex(OSError, "Simulated installation failure"),
        ):
            reset_collector.replace_state(self.operator, stage, 1000, False)

        self.assertEqual(
            (self.operator / YAML_FILENAME).read_text(), "old YAML"
        )

        for filename in COMPILED_FILENAMES:
            self.assertEqual(
                (self.compiled / filename).read_text(), "old compiled"
            )

        self.assertEqual(database.read_bytes(), b"old observations")
        self.assertTrue((self.operator / "findings/original.txt").is_file())
        self.assertFalse((self.operator / "findings/new.txt").exists())


if __name__ == "__main__":
    unittest.main()
