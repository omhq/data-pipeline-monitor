import json
import subprocess
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from typing import Any
from unittest.mock import patch

from investigator.runtime import (
    control,
    health,
    install,
    monitor_state,
    services,
)
from investigator.runtime import reset_collector as reset
from monitor import pool, state
from monitor.configurations import CONFIGURATIONS
from monitor.configure import TEMPLATES, configure
from observations import store
from tests.monitor.test_pool import EVENT

APPROVED: dict[str, Any] = {
    "account_id": "111111111111",
    "region": "us-east-1",
    "log_group": "/example",
    "health_resources": {},
    "authentication": {"source": "instance"},
    "host_role_arn": "arn:aws:iam::111111111111:role/observer",
    "role_arn": "arn:aws:iam::111111111111:role/investigator",
}


class HostTests(unittest.TestCase):
    """Exercise host maintenance with Hermes disabled."""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        directory = Path(temporary.name)
        self.root = directory / "srv"
        self.state = directory / "state"
        self.compiled = directory / "etc"
        (self.root / "ops").mkdir(parents=True)
        self.state.mkdir()
        self.commands: list[tuple[str, ...]] = []
        configure(self.root, TEMPLATES, APPROVED, self.compiled)
        runtime = self.compiled / "runtime.json"
        runtime.write_text(json.dumps(APPROVED))
        (self.root / "ops/investigator.runtime.json").write_text("{}")

        for target, name, value in (
            (control, "ROOT", self.root),
            (control, "OPS", self.root / "ops"),
            (control, "hermes_enabled", lambda: False),
            (control, "run", self.run_command),
            (health, "ROOT", self.root),
            (health, "hermes_enabled", lambda: False),
            (health, "active", lambda _unit: True),
            (monitor_state, "STATE", self.state),
            (monitor_state.os, "chown", lambda *_arguments: None),
            (reset, "ROOT", self.root),
            (reset, "CONFIGURATION", self.compiled),
            (reset, "RUNTIME_CONFIG", runtime),
            (state, "DIRECTORY", self.state),
        ):
            change = patch.object(target, name, value)
            change.start()
            self.addCleanup(change.stop)

        with closing(pool.connect(self.state / pool.FILENAME)) as events:
            with events:
                pool.emit(events, [EVENT])

    def run_command(
        self, *command: str | Path, **_options: object
    ) -> subprocess.CompletedProcess[str]:
        self.commands.append(tuple(str(item) for item in command))
        return subprocess.CompletedProcess(command, 0, "")

    def events(self) -> int:
        with closing(pool.connect(self.state / pool.FILENAME)) as events:
            return len(pool.read_after(events, 0, 0, 10))

    def test_start_and_pause_touch_only_monitoring_units(self) -> None:
        control.start_services()
        control.pause()
        used = {item for command in self.commands for item in command}
        self.assertTrue(set(services.MONITOR_TIMERS) <= used)
        self.assertFalse(used & set(install.AGENT_UNITS))
        self.assertNotIn("docker", used)

    def test_agent_commands_explain_that_hermes_is_disabled(self) -> None:
        with self.assertRaisesRegex(SystemExit, "needs Hermes"):
            control.require_hermes("chat")

    def test_reset_archives_events_without_an_investigation_queue(
        self,
    ) -> None:
        (self.root / "ops/enabled").touch()
        (self.state / state.CHECKS_FILENAME).write_bytes(b"check history")
        archive = reset.reset_collector("15m")
        self.assertEqual(self.events(), 0)
        self.assertTrue((archive / pool.FILENAME).is_file())
        self.assertTrue((self.root / "ops/enabled").exists())
        self.assertEqual(
            (self.state / state.CHECKS_FILENAME).read_bytes(), b"check history"
        )
        self.assertFalse((self.root / "findings").exists())

        with closing(store.connect(self.state / store.FILENAME)) as evidence:
            self.assertEqual(
                evidence.execute("SELECT COUNT(*) FROM sources").fetchone()[0],
                1,
            )

    def test_checkpoint_and_restore_work_without_agent_state(self) -> None:
        with closing(pool.connect(self.state / pool.FILENAME)) as events:
            before = pool.pool_id(events)

        saved = control.checkpoint()
        rules = self.root / "log-rules.yaml"
        original = rules.read_bytes()
        rules.write_text("changed")
        (self.state / pool.FILENAME).unlink()

        with patch.object(
            control.subprocess,
            "run",
            return_value=subprocess.CompletedProcess([], 3),
        ):
            control.restore_files(saved)

        self.assertEqual(rules.read_bytes(), original)
        self.assertEqual(self.events(), 1)

        with closing(pool.connect(self.state / pool.FILENAME)) as events:
            self.assertNotEqual(pool.pool_id(events), before)

    def test_health_uses_monitoring_heartbeats_alone(self) -> None:
        self.assertEqual(health.healthy()["mode"], "paused")
        self.assertTrue(health.healthy()["healthy"])
        (self.root / "ops/enabled").touch()
        self.assertEqual(len(health.healthy()["issues"]), 3)
        now = int(time.time())

        for name in ("poll", "log-rules", "pipeline-health"):
            (self.state / f"last-{name}.json").write_text(
                json.dumps({"completed_at": now, "status": "ready"})
            )

        self.assertEqual(health.healthy()["issues"], [])

    def test_every_installed_unit_has_a_source_file(self) -> None:
        for name in (*install.MONITOR_UNITS, *install.AGENT_UNITS):
            path = install.RELEASE / "investigator/runtime" / name
            self.assertTrue(path.is_file(), name)

        target = install.RELEASE / "investigator/runtime/hermes-lab.target"
        self.assertNotIn("investigation", target.read_text())
        self.assertEqual(len(CONFIGURATIONS.entries), 3)


if __name__ == "__main__":
    unittest.main()
