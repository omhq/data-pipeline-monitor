import tempfile
import unittest
from pathlib import Path
from typing import Any

from monitor.access import load_access
from monitor.connectors import SavedConnectors
from monitor.definitions import Definitions
from monitor.service import Service
from nodes.workbench import Workbench
from observations.yaml import dump_yaml
from tests.readers.support import AWS, FakeLogs

SETTINGS: dict[str, Any] = {"version": 1}


def jobs(**rule: Any) -> str:
    """A definition that says every started job must finish at once."""
    value = {
        "version": 1,
        "nodes": {
            "app": {
                "connector": "aws",
                "cloudwatch_logs": "/app",
                "delay": "0s",
                "every": "1s",
            }
        },
        "pipelines": {
            "jobs": {
                "things": {"job": {}},
                "events": {
                    "started": {
                        "node": "app",
                        "when": {"at": "start"},
                        "thing": {"job": "job"},
                    },
                    "done": {
                        "node": "app",
                        "when": {"at": "done"},
                        "thing": {"job": "job"},
                    },
                },
                "rules": {
                    "finishes": {
                        "after": "started",
                        "expect": "done",
                        "within": "1s",
                        **rule,
                    }
                },
            }
        },
    }
    return dump_yaml(value).decode()


class MonitorTestCase(unittest.TestCase):
    """A monitor with made-up logs and folders of its own."""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.config = Path(temporary.name) / "config"
        self.data = Path(temporary.name) / "data"
        self.approvals = Path(temporary.name) / "access"
        self.config.mkdir()
        self.approvals.mkdir()
        self.data.mkdir()

    def write(self, settings: dict[str, Any]) -> None:
        (self.config / "settings.yaml").write_bytes(dump_yaml(settings))

    def connect(self, name: str, connector: dict[str, Any]) -> None:
        """Do what a person does with make connect."""
        SavedConnectors(self.approvals).save(
            name, dump_yaml(connector).decode()
        )

    def start(self, settings: dict[str, Any] = SETTINGS) -> None:
        self.write(settings)
        self.connect("aws", AWS)
        self.access = load_access(self.config, self.approvals)
        saved = self.access.approved.connectors
        assert isinstance(saved, SavedConnectors)
        self.logs = FakeLogs(saved["aws"].setting)
        self.logs.lines = []
        saved.made["aws"] = saved.saved()["aws"], self.logs
        self.definitions = Definitions(
            self.data, Workbench(self.access.approved)
        )
        self.addCleanup(self.definitions.close)
        self.service = Service(self.access, self.definitions, self.data)
        self.addCleanup(self.service.close)

    def publish(self, name: str, yaml: str) -> None:
        self.definitions.save_draft(name, yaml)
        self.definitions.publish(name)
