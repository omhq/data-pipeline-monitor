import unittest
from importlib import import_module
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import Mock

import yaml

from tests.investigator.test_executor import CONFIG, NOW
from tool_boundary.catalog import ToolPackages
from tool_boundary.executor import Executor
from tool_boundary.loader import load_tools
from tool_boundary.models import PolicyDenied
from tool_boundary.registered import REGISTRY
from tool_boundary.registry import ToolRegistry
from tool_boundary.results import Evidence
from tool_boundary.selection import select_toolsets
from tool_boundary.services.base import CliRequest, Scope, ToolProvider
from tool_boundary.validation import fields, require
from tool_boundary.wire import ExecutionError

if TYPE_CHECKING:
    from tool_boundary.contracts import ToolExtension
    from tool_boundary.models import ApprovedAction, ResolvedRead

ROOT = Path(__file__).resolve().parents[2]


class ExampleProvider(ToolProvider):
    package = "example-evidence"
    toolset = "example_evidence"
    service = "example"
    modes = {"resources": frozenset({"read_example"})}

    def __init__(
        self,
        configuration: dict[str, Any],
        extension: ToolExtension | None = None,
    ) -> None:
        super().__init__(configuration, extension)
        self.target = self.host_options(configuration, True)["target"]

    @classmethod
    def agent_options(cls, entry: object, enabled: bool) -> dict[str, Any]:
        if (
            type(entry) is not dict
            or set(entry) != {"target"}
            or type(entry["target"]) is not str
            or not entry["target"]
        ):
            raise ValueError("Invalid example configuration")

        return entry.copy()

    @classmethod
    def host_options(
        cls, configuration: dict[str, Any], enabled: bool
    ) -> dict[str, Any]:
        return cls.agent_options(
            {"target": configuration.get("example_target")}, enabled
        )

    def resources(self) -> dict[str, Any]:
        return {"example_targets": [self.target]}

    def validate_scope(self, scope: Scope) -> None:
        require(scope.resources().profile == "lab", "invalid_context")

    def authorize(
        self,
        scope: Scope,
        tool: str,
        arguments: dict[str, Any],
        maximum: int,
        now: int,
    ) -> ResolvedRead:
        fields(arguments, {"target"}, {"max_bytes"})
        require(arguments["target"] == self.target, "resource_not_allowed")
        return self.service, "ReadExample", {"Target": self.target}, None, None

    def request(self, action: ApprovedAction) -> CliRequest:
        require(action.operation == "ReadExample", "invalid_execution_plan")
        return self.command(action, "read-example", {"Target": "--target"})

    def normalize(
        self,
        action: ApprovedAction,
        response: dict[str, Any],
        body: bytes | None,
    ) -> Evidence:
        if type(response.get("items")) is not list or any(
            type(item) is not dict or type(item.get("id")) is not str
            for item in response["items"]
        ):
            raise ExecutionError("invalid_example_response")

        references = [
            {"reference": "example:" + item["id"], "observation": "record"}
            for item in response["items"]
        ]
        return Evidence(
            {"items": response["items"]}, references, collection="items"
        )


class RegistryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.registry = ToolRegistry(ExampleProvider)
        self.configuration = {
            **CONFIG,
            "tool_packages": ["example-evidence"],
            "example_target": "orders",
        }
        self.backend = Mock()
        self.backend.authenticate.return_value = {"credential": "host-only"}
        self.backend.execute.return_value = (
            {"items": [{"id": str(index)} for index in range(30)]},
            None,
        )
        self.audit = Mock()
        self.executor = Executor(
            self.configuration,
            self.backend,
            self.audit,
            clock=lambda: NOW,
            registry=self.registry,
        )
        self.token = self.executor.register({"profile": "lab"})["context_id"]

    def request(self, target: str = "orders") -> dict[str, Any]:
        return {
            "context_id": self.token,
            "request": {
                "tool": "read_example",
                "arguments": {"target": target},
            },
        }

    def test_non_aws_service_owns_its_scope_validation(self) -> None:
        executor = Executor(
            {
                **self.configuration,
                "account_id": "local",
                "region": "local",
                "bucket": "--unused-bucket",
                "log_group": "unused\nlog-group",
            },
            self.backend,
            self.audit,
            clock=lambda: NOW,
            registry=self.registry,
        )
        token = executor.register({"profile": "lab"})["context_id"]
        response = executor.execute({**self.request(), "context_id": token})
        self.assertTrue(response["ok"], response)

    def test_new_service_uses_shared_execution_and_citation_limits(
        self,
    ) -> None:
        result = self.executor.execute(self.request())
        self.assertTrue(result["ok"], result)
        self.assertEqual(len(result["data"]["items"]), 20)
        self.assertEqual(len(result["references"]), 20)
        self.assertTrue(result["truncated"])
        action = self.backend.execute.call_args.args[0]
        request = self.executor.providers.service(action.service).request(
            action
        )
        self.assertEqual(request.arguments, ("--target", "orders"))
        self.assertEqual(self.executor.sessions[self.token].policy._calls, 1)
        self.assertNotIn("host-only", str(self.audit.mock_calls))
        receipt = self.executor.evidence(
            self.token,
            [{"evidence_id": result["evidence_id"], "reference": "example:0"}],
        )
        self.assertEqual(receipt["receipts"][0]["sha256"], result["sha256"])

        with self.assertRaises(PolicyDenied):
            self.executor.evidence(
                self.token,
                [
                    {
                        "evidence_id": result["evidence_id"],
                        "reference": "example:29",
                    }
                ],
            )

    def test_yaml_and_host_settings_normalize_to_the_same_selection(
        self,
    ) -> None:
        configuration = yaml.safe_load("""
plugins:
  enabled: [example-evidence]
  entries:
    example-evidence:
      target: orders
""")
        selected = ToolPackages.from_agent_config(configuration, self.registry)
        host = ToolPackages.from_executor_config(
            self.configuration, self.registry
        )
        self.assertEqual(selected, host)
        self.assertEqual(selected.toolsets, ("example_evidence",))
        self.assertEqual(selected.tools, frozenset({"read_example"}))
        configuration["plugins"]["entries"]["example-evidence"]["target"] = (
            "different"
        )
        self.assertNotEqual(
            ToolPackages.from_agent_config(configuration, self.registry), host
        )
        loaded = load_tools(
            {
                "tool_packages": ["example-evidence"],
                "example_target": "orders",
            },
            registry=self.registry,
        )
        self.assertEqual(loaded.describe(), {"example_targets": ["orders"]})

    def test_unauthorized_and_disabled_tools_do_not_reserve_or_execute(
        self,
    ) -> None:
        denied = self.executor.execute(self.request("elsewhere"))
        self.assertEqual(denied["error"], "resource_not_allowed")
        self.assertEqual(self.executor.sessions[self.token].policy._calls, 0)
        disabled = Executor(
            {**self.configuration, "tool_packages": []},
            self.backend,
            self.audit,
            clock=lambda: NOW,
            registry=self.registry,
        )
        token = disabled.register({"profile": "lab"})["context_id"]
        request = {**self.request(), "context_id": token}
        self.assertEqual(disabled.execute(request)["error"], "tool_disabled")
        self.assertEqual(disabled.sessions[token].policy._calls, 0)
        self.backend.authenticate.assert_not_called()
        self.backend.execute.assert_not_called()

    def test_invalid_results_fail_closed_without_a_receipt(self) -> None:
        self.backend.execute.return_value = ({"items": "invalid"}, None)
        response = self.executor.execute(self.request())
        self.assertEqual(response["error"], "invalid_example_response")
        self.assertEqual(self.executor.sessions[self.token].receipts, {})
        self.assertEqual(self.executor.sessions[self.token].policy._calls, 1)

    def test_unknown_entries_and_code_loading_options_are_rejected(
        self,
    ) -> None:
        for entries in (
            {"unregistered": {}},
            {"example-evidence": {"target": "orders", "module": "elsewhere"}},
        ):
            with self.assertRaises(ValueError):
                ToolPackages.from_agent_config(
                    {
                        "plugins": {
                            "enabled": ["example-evidence"],
                            "entries": entries,
                        }
                    },
                    self.registry,
                )

        with self.assertRaises(ValueError):
            ToolRegistry(ExampleProvider, ExampleProvider)

        with self.assertRaises(ValueError):
            ToolRegistry(ToolProvider)

    def test_registered_package_tools_match_their_installed_plugins(
        self,
    ) -> None:
        registered_tools = {}

        for name, provider in REGISTRY.packages.items():
            directory = ROOT / provider.plugin_directory()
            manifest = yaml.safe_load((directory / "plugin.yaml").read_text())
            self.assertEqual(manifest["name"], name)
            package = import_module(
                ".".join(provider.plugin_directory().parts)
            )
            context = Mock()
            package.register(context)
            actual = {
                call.kwargs["name"]
                for call in context.register_tool.call_args_list
            }
            self.assertEqual(actual, provider.tools())
            self.assertEqual(
                {
                    call.kwargs["toolset"]
                    for call in context.register_tool.call_args_list
                },
                {provider.toolset},
            )
            registered_tools[name] = actual

        configuration = yaml.safe_load(
            (ROOT / "investigator/runtime/config.yaml").read_text()
        )
        selection = ToolPackages.from_agent_config(configuration)
        self.assertEqual(
            selection.tools,
            frozenset().union(
                *(registered_tools[name] for name in selection.enabled)
            ),
        )
        self.assertEqual(
            select_toolsets(configuration, selection.manifest()),
            selection.toolsets,
        )

    def test_model_selection_cannot_enable_a_host_disabled_package(
        self,
    ) -> None:
        selection = ToolPackages.from_executor_config(CONFIG)

        with self.assertRaises(ValueError):
            select_toolsets(
                {
                    "plugins": {
                        "enabled": ["hermes-cloudtrail"],
                        "entries": {
                            "hermes-cloudtrail": {
                                "resource_names": ["outside"]
                            }
                        },
                    }
                },
                selection.manifest(),
            )

        with self.assertRaises(ValueError):
            select_toolsets(
                {
                    "plugins": {
                        "enabled": ["hermes-cloudwatch"],
                        "entries": {
                            "hermes-cloudwatch": {"module": "unreviewed"}
                        },
                    }
                },
                selection.manifest(),
            )
