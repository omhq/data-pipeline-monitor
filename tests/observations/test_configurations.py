import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import patch

from investigator.runtime import monitor_state, reset_collector
from monitor import pool
from monitor.configurations import CONFIGURATIONS
from monitor.configure import TEMPLATES, configure
from observations.configurations.base import Configuration, ConfigurationGraph
from observations.configurations.registry import (
    ConfigurationRegistry,
    ConfigurationSpec,
)
from observations.subscriptions import Consumer, bindings, manifest
from observations.yaml import dump_yaml, load_yaml

from .test_health_consumer import CONFIG

EXAMPLE = ConfigurationSpec(
    identifier="example",
    yaml_filename="example.yaml",
    compiled_filename="example.json",
    provider="tests.observations.test_configurations:ExampleConfiguration",
    template=Path("examples/consumer.yaml"),
)


class ExampleConfiguration(Configuration):
    @classmethod
    def load(
        cls,
        source: Path,
        approved: dict[str, Any],
        *,
        resolve_template: bool = False,
    ) -> ExampleConfiguration:
        return cls(load_yaml(source))

    def consumers(self) -> tuple[Consumer, ...]:
        return (manifest(self.definition),)

    def validate_graph(self, graph: ConfigurationGraph) -> None:
        if self.definition.get("reject"):
            raise ValueError("Example configuration rejected")

    def compile(self, graph: ConfigurationGraph) -> dict[str, Any]:
        return {
            "sources": bindings(self.consumers()[0], graph.collection),
        }


class ConfigurationTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.operator = self.root / "operator"
        self.templates = self.root / "templates"
        self.compiled = self.root / "compiled"
        self.state = self.root / "state"
        self.state.mkdir()
        self.operator.mkdir()
        self.templates.mkdir()
        self.registry = ConfigurationRegistry(
            CONFIGURATIONS.catalog, *CONFIGURATIONS.entries[1:], EXAMPLE
        )

        for entry in CONFIGURATIONS.entries:
            entry.template_path(self.templates).write_bytes(
                entry.template_path(TEMPLATES).read_bytes()
            )

        self.example = {
            "consumer": {
                "id": "example",
                "enabled": True,
                "subscriptions": {
                    "processor_logs": {
                        "poll_interval": "15s",
                        "initial_lookback": "1h",
                        "overlap": "1m",
                    }
                },
            }
        }
        template = EXAMPLE.template_path(self.templates)
        template.parent.mkdir()
        template.write_bytes(dump_yaml(self.example))

    def configure(self) -> dict[str, Any]:
        return configure(
            self.operator,
            self.templates,
            CONFIG,
            self.compiled,
            registry=self.registry,
        )

    def test_registration_drives_loading_planning_and_compiled_output(
        self,
    ) -> None:
        compiled = self.configure()
        self.assertEqual(
            set(compiled["consumers"]),
            {"log_rules", "pipeline_health", "example"},
        )
        self.assertEqual(len(compiled["feeds"]), 1)
        self.assertEqual(
            next(iter(compiled["feeds"].values()))["interval"], 15
        )
        self.assertEqual(
            json.loads(
                (self.compiled / EXAMPLE.compiled_filename).read_bytes()
            ),
            {"sources": compiled["consumers"]["example"]},
        )
        self.assertEqual(
            load_yaml(self.operator / EXAMPLE.yaml_filename), self.example
        )

        installed = self.operator / EXAMPLE.yaml_filename
        original = b"# Keep your comments\n" + installed.read_bytes()
        installed.write_bytes(original)
        self.configure()
        self.assertEqual(installed.read_bytes(), original)

    def test_graph_validation_finishes_before_any_file_is_installed(
        self,
    ) -> None:
        template = EXAMPLE.template_path(self.templates)
        template.write_bytes(dump_yaml({**self.example, "reject": True}))

        with self.assertRaisesRegex(
            ValueError, "Example configuration rejected"
        ):
            self.configure()

        self.assertEqual(list(self.operator.iterdir()), [])
        self.assertFalse(self.compiled.exists())

    def test_registration_extends_snapshot_and_restore_without_loading_code(
        self,
    ) -> None:
        self.configure()
        backup = self.root / "backup"
        restored = self.root / "restored"
        backup.mkdir()
        restored.mkdir()

        with (
            patch.object(monitor_state, "STATE", self.state),
            patch.object(monitor_state.os, "chown"),
            patch.object(ConfigurationSpec, "load") as load,
        ):
            pool.connect(self.state / pool.FILENAME).close()
            monitor_state.snapshot(
                self.operator, backup, registry=self.registry
            )
            monitor_state.restore(restored, backup, registry=self.registry)
            load.assert_not_called()

        self.assertTrue((backup / pool.FILENAME).is_file())
        for filename in self.registry.yaml_filenames:
            self.assertEqual(
                (restored / filename).read_bytes(),
                (self.operator / filename).read_bytes(),
            )

    def prepare_reset(self) -> tuple[Path, Path]:
        stage = self.root / "stage"
        (stage / "findings").mkdir(parents=True)
        (stage / "compiled").mkdir()
        (self.operator / "findings").mkdir()
        self.compiled.mkdir()
        (self.operator / "findings/original.txt").write_text("old finding")
        (stage / "findings/new.txt").write_text("new finding")

        for filename in self.registry.yaml_filenames:
            (self.operator / filename).write_text("old YAML")
            (stage / filename).write_text("new YAML")

        for filename in self.registry.compiled_filenames:
            (self.compiled / filename).write_text("old compiled")
            (stage / "compiled" / filename).write_text("new compiled")

        database = self.state / "observations.sqlite3"
        database.write_bytes(b"old observations")
        (stage / "observations.sqlite3").write_bytes(b"new observations")
        return stage, database

    def test_reset_includes_registered_sources_and_compiled_files(
        self,
    ) -> None:
        stage, _ = self.prepare_reset()

        with (
            patch.object(reset_collector, "CONFIGURATION", self.compiled),
            patch.object(monitor_state, "STATE", self.state),
            patch.object(monitor_state.os, "chown"),
        ):
            archive = reset_collector.replace_state(
                self.operator, stage, 1000, False, registry=self.registry
            )

        self.assertEqual(
            (archive / EXAMPLE.yaml_filename).read_text(), "old YAML"
        )
        self.assertEqual(
            (archive / "compiled" / EXAMPLE.compiled_filename).read_text(),
            "old compiled",
        )
        self.assertEqual(
            (self.operator / EXAMPLE.yaml_filename).read_text(), "new YAML"
        )
        self.assertEqual(
            (self.compiled / EXAMPLE.compiled_filename).read_text(),
            "new compiled",
        )
        self.assertTrue((archive / "findings/original.txt").is_file())
        self.assertTrue((self.operator / "findings/new.txt").is_file())

    def test_failed_reset_restores_the_whole_registered_configuration(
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
                and destination == self.compiled / EXAMPLE.compiled_filename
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
            reset_collector.replace_state(
                self.operator, stage, 1000, False, registry=self.registry
            )

        for filename in self.registry.yaml_filenames:
            self.assertEqual(
                (self.operator / filename).read_text(), "old YAML"
            )

        for filename in self.registry.compiled_filenames:
            self.assertEqual(
                (self.compiled / filename).read_text(), "old compiled"
            )

        self.assertEqual(database.read_bytes(), b"old observations")
        self.assertTrue((self.operator / "findings/original.txt").is_file())
        self.assertFalse((self.operator / "findings/new.txt").exists())

    def test_duplicate_registrations_and_invalid_providers_are_rejected(
        self,
    ) -> None:
        for duplicate in (
            replace(EXAMPLE, identifier=CONFIGURATIONS.catalog.identifier),
            replace(
                EXAMPLE, yaml_filename=CONFIGURATIONS.catalog.yaml_filename
            ),
            replace(
                EXAMPLE,
                compiled_filename=CONFIGURATIONS.catalog.compiled_filename,
            ),
        ):
            with self.subTest(duplicate=duplicate):
                with self.assertRaisesRegex(ValueError, "Duplicate"):
                    ConfigurationRegistry(CONFIGURATIONS.catalog, duplicate)

        invalid = replace(EXAMPLE, provider="builtins:dict")
        with self.assertRaisesRegex(
            ValueError, "Invalid configuration provider"
        ):
            invalid.load(EXAMPLE.template_path(self.templates), CONFIG)
