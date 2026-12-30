import tempfile
import unittest
from pathlib import Path
from typing import Any

from monitor.access import load_access
from monitor.definitions import Definitions
from monitor.service import Service
from nodes.workbench import Workbench
from observations.yaml import dump_yaml
from tests.nodes.support import AWS, FakeLogs

ACCESS: dict[str, Any] = {"version": 1, "connections": {"aws": AWS}}


def jobs(**rule: Any) -> str:
    """A definition that says every started job must finish at once."""
    value = {
        "version": 1,
        "sources": {
            "app": {
                "node": "cloudwatch_logs",
                "connection": "aws",
                "log_group": "/app",
                "delay": "0s",
                "every": "1s",
            }
        },
        "pipelines": {
            "jobs": {
                "things": {"job": {}},
                "events": {
                    "started": {
                        "source": "app",
                        "when": {"at": "start"},
                        "thing": {"job": "job"},
                    },
                    "done": {
                        "source": "app",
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
        self.config.mkdir()
        self.data.mkdir()

    def write(self, access: dict[str, Any]) -> None:
        (self.config / "access.yaml").write_bytes(dump_yaml(access))

    def start(self, access: dict[str, Any] = ACCESS) -> None:
        self.write(access)
        self.access = load_access(self.config)
        self.logs = FakeLogs.replace_in(self.access.connections, "aws", [])
        self.definitions = Definitions(
            self.data, Workbench(self.access.connections)
        )
        self.addCleanup(self.definitions.close)
        self.service = Service(self.access, self.definitions, self.data)
        self.addCleanup(self.service.close)

    def publish(self, name: str, yaml: str) -> None:
        self.definitions.save_draft(name, yaml)
        self.definitions.publish(name)
