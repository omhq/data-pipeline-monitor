import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]


class PackageBoundaryTests(unittest.TestCase):
    def run_copy(
        self,
        packages: tuple[str, ...],
        probe: str,
        *,
        site_packages: bool = False,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)

            for package in packages:
                shutil.copytree(
                    PROJECT_ROOT / package,
                    root / package,
                    ignore=shutil.ignore_patterns("__pycache__"),
                )

            command = [sys.executable, "-E"]
            if not site_packages:
                command.append("-S")

            result = subprocess.run(
                [*command, "-c", probe],
                cwd=root,
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )

        self.assertEqual(result.returncode, 0, result.stderr)

    def test_incident_storage_imports_and_runs_alone(self) -> None:
        self.run_copy(
            ("incidents",),
            """
import importlib
import pkgutil
import sys
from contextlib import closing
import incidents
from incidents.database import connect
from incidents.queue import budget_status

for module in pkgutil.walk_packages(incidents.__path__, "incidents."):
    importlib.import_module(module.name)
with closing(connect("incidents.sqlite3")) as database:
    assert budget_status(database, 100)["used"] == 0
    assert database.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
assert all(
    name.split(".")[0] in sys.stdlib_module_names | {"incidents", "__main__"}
    for name in sys.modules
)
""",
        )

    def test_collection_imports_and_runs_without_incident_or_agent_code(
        self,
    ) -> None:
        self.run_copy(
            ("collector", "observations", "aws_access"),
            """
import importlib
import pkgutil
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock
import collector
from collector.definition import plan, resolve_sources
from collector.registered import CONNECTORS
from collector.poll import poll
from observations.models import Event, Page
from observations.store import connect
from observations.subscriptions import parse

for module in pkgutil.walk_packages(collector.__path__, "collector."):
    importlib.import_module(module.name)
consumer = parse({
    "id": "example", "enabled": True, "subscriptions": {"logs": {
        "poll_interval": "15s", "initial_lookback": "1m", "overlap": "0s"
    }}
})
configuration = {
    "account_id": "111111111111", "region": "us-east-1",
    "log_group": "/example",
    "authentication": {"source": "instance"},
    "host_role_arn": "arn:aws:iam::111111111111:role/observer",
    "role_arn": "arn:aws:iam::111111111111:role/investigator",
}
compiled = plan(resolve_sources({"version": 2, "sources": {"logs": {
    "connector": "cloudwatch_logs", "region": "us-east-1",
    "location": "/example"
}}}, CONNECTORS.configure(configuration)), (consumer,))
reader = Mock()
reader.read.return_value = Page((Event("one", 999000, {
    "eventId": "one", "timestamp": 999000, "message": "successful load",
    "logStreamName": "stream"
}),), None)
with closing(connect(Path("observations.sqlite3"))) as database:
    poll(compiled, database, 1000, reader)
    assert database.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 1
reader.read.assert_called_once()
""",
            site_packages=True,
        )

    def test_monitoring_engine_emits_events_without_agent_code(self) -> None:
        self.run_copy(
            ("collector", "observations", "aws_access", "legacy_monitor"),
            """
import importlib
import json
import pkgutil
from contextlib import closing
from pathlib import Path
import legacy_monitor
from legacy_monitor import pool
from legacy_monitor.configure import TEMPLATES, configure
from legacy_monitor.log_rules.consumer import consume
from observations import store
from observations.models import Event
from collector.definition import feeds

for module in pkgutil.walk_packages(
    legacy_monitor.__path__, "legacy_monitor."
):
    importlib.import_module(module.name)

approved = {
    "account_id": "111111111111", "region": "us-east-1",
    "log_group": "/example", "health_resources": {},
    "authentication": {"source": "instance"},
    "host_role_arn": "arn:aws:iam::111111111111:role/observer",
    "role_arn": "arn:aws:iam::111111111111:role/investigator",
}
root = Path("operator")
root.mkdir()
compiled = configure(root, TEMPLATES, approved, Path("compiled"))
rules = json.loads(Path("compiled/log-rules.json").read_text())
message = json.dumps({"pipeline": "synthetic-loader", "status": "failed"})
record = {"eventId": "one", "timestamp": 999000, "message": message,
          "logStreamName": "stream"}
with (
    closing(store.connect(Path(store.FILENAME))) as observations,
    closing(pool.connect(Path(pool.FILENAME))) as events,
):
    source = feeds(compiled)[0].source
    with observations:
        store.register(observations, source, 900000)
        store.append(
            observations, source, (Event("one", 999000, record),), 1000
        )
    status = consume(rules, compiled, observations, events, 1000)
    assert status["events_emitted"] == 1, status
    assert pool.counts(events, 0)["bad"] == 1
""",
            site_packages=True,
        )

    def test_tracking_engine_runs_without_collection_or_providers(
        self,
    ) -> None:
        self.run_copy(
            ("engine", "observations"),
            """
import importlib
import pkgutil
import sys
import engine

for module in pkgutil.walk_packages(engine.__path__, "engine."):
    importlib.import_module(module.name)
assert all(
    name.split(".")[0]
    in sys.stdlib_module_names | {"engine", "observations", "__main__"}
    for name in sys.modules
)
""",
        )

    def test_monitor_runs_without_agent_code_or_older_checks(self) -> None:
        self.run_copy(
            (
                "collector",
                "observations",
                "aws_access",
                "engine",
                "connectors",
                "readers",
                "nodes",
                "monitor",
            ),
            """
import importlib
import pkgutil
from contextlib import closing
from pathlib import Path
import monitor
from monitor.access import Access
from monitor.definitions import Definitions
from monitor.events import read_events
from monitor.service import Service
from connectors.approved import Approved
from nodes.workbench import Workbench

for module in pkgutil.walk_packages(monitor.__path__, "monitor."):
    if module.name != "monitor.__main__":
        importlib.import_module(module.name)

approved = Approved({})
yaml = '''
version: 1
nodes:
  timetable: {schedule: 1m}
pipelines:
  jobs:
    things: {job: {}}
    events: {due: {node: timetable, thing: {job: name}}}
    rules: {never_due: {never: due}}
'''
data = Path(".")
with (
    closing(Definitions(data, Workbench(approved))) as definitions,
    closing(Service(Access(approved), definitions, data)) as service,
):
    assert definitions.save_draft("jobs", yaml)["valid"]
    definitions.publish("jobs")
    assert service.cycle() == []
    found = read_events(data, limit=100)
    assert len(found) > 50 and found[0]["level"] == "bad", found
""",
            site_packages=True,
        )

    def test_model_selection_imports_without_host_implementations(
        self,
    ) -> None:
        self.run_copy(
            ("tool_boundary",),
            """
import sys
from tool_boundary.selection import select_toolsets
result = select_toolsets(
    {"plugins": {"enabled": ["example"]}},
    {"version": 1, "packages": {"example": {
        "enabled": True, "toolset": "example_tools", "options": {}
    }}}
)
assert result == ("example_tools",)
host_modules = (
    "tool_boundary.services", "tool_boundary.providers",
    "tool_boundary.registry", "tool_boundary.policy"
)
assert not any(name.startswith(host_modules) for name in sys.modules)
""",
        )

    def test_boundary_core_imports_without_yaml_or_agent_packages(
        self,
    ) -> None:
        self.run_copy(
            ("tool_boundary", "observations", "aws_access"),
            "import tool_boundary.executor; import tool_boundary.server",
        )

    def test_executor_loads_monitoring_definitions_without_yaml_or_collector(
        self,
    ) -> None:
        self.run_copy(
            (
                "tool_boundary",
                "observations",
                "aws_access",
                "legacy_monitor",
                "investigator/capabilities",
            ),
            "import investigator.capabilities.pipeline_health.server",
        )

    def test_configuration_inventory_imports_without_parsers_or_providers(
        self,
    ) -> None:
        self.run_copy(
            ("observations", "legacy_monitor", "investigator"),
            """
import sys
from legacy_monitor.configurations import YAML_FILENAME
from investigator.runtime import monitor_state

assert monitor_state.YAML_FILENAME is YAML_FILENAME
assert not any(name.startswith((
    "yaml", "collector", "legacy_monitor.pipeline_health",
    "legacy_monitor.log_rules"
)) for name in sys.modules)
""",
        )


if __name__ == "__main__":
    unittest.main()
