import io
import json
import time
import unittest
from typing import Any

from monitor.mcp import MAX_MESSAGE_BYTES, serve
from monitor.tools import Tools

from .support import MonitorTestCase, jobs

NODE = "connector: aws\ncloudwatch_logs: /app"
META = {"io.modelcontextprotocol/protocolVersion": "2026-07-28"}


class McpTests(MonitorTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.start()
        self.tools = Tools(self.definitions, self.data)

    def send(self, *lines: bytes) -> list[dict[str, Any]]:
        outgoing = io.StringIO()
        serve(self.tools, io.BytesIO(b"".join(lines)), outgoing)
        return [json.loads(line) for line in outgoing.getvalue().splitlines()]

    def ask(self, method: str, **parameters: Any) -> dict[str, Any]:
        message = {
            "jsonrpc": "2.0",
            "id": 7,
            "method": method,
            "params": {"_meta": META, **parameters},
        }
        (answer,) = self.send(json.dumps(message).encode() + b"\n")
        self.assertEqual(answer["id"], 7)
        return answer

    def use(self, tool: str, **arguments: Any) -> Any:
        answer = self.ask("tools/call", name=tool, arguments=arguments)
        result = answer["result"]
        self.assertFalse(result["isError"], result)
        return json.loads(result["content"][0]["text"])

    def mistake(self, tool: str, **arguments: Any) -> str:
        answer = self.ask("tools/call", name=tool, arguments=arguments)
        self.assertTrue(answer["result"]["isError"])
        return answer["result"]["content"][0]["text"]

    def test_a_client_can_connect(self) -> None:
        found = self.ask("server/discover")["result"]
        self.assertEqual(found["supportedVersions"], ["2026-07-28"])
        self.assertIn("save_draft", found["instructions"])

    def test_another_version_is_refused_with_advice(self) -> None:
        other = {"io.modelcontextprotocol/protocolVersion": "2099-01-01"}

        for method, meta in (("tools/list", other), ("initialize", {})):
            error = self.ask(method, _meta=meta)["error"]
            self.assertEqual(error["code"], -32022)
            self.assertIn("need an update", error["message"])

    def test_what_is_not_a_request_does_not_stop_it(self) -> None:
        def request(method: str, parameters: object) -> bytes:
            message = {"id": 1, "method": method, "params": parameters}
            return json.dumps(message).encode() + b"\n"

        answers = self.send(
            b"nonsense\n",
            b"[]\n",
            b'{"method": "notifications/cancelled"}\n',
            request("other", {"_meta": META}),
            request("tools/list", 3),
            request("tools/list", {"_meta": META}),
            b" " * (MAX_MESSAGE_BYTES + 1),
        )
        self.assertEqual(
            [item.get("error", {}).get("code") for item in answers],
            [-32700, -32600, -32601, -32602, None, -32600],
        )

    def test_every_tool_describes_itself(self) -> None:
        for tool in self.ask("tools/list")["result"]["tools"]:
            schema = tool["inputSchema"]
            self.assertTrue(tool["description"])
            self.assertLessEqual(
                set(schema["required"]), schema["properties"].keys()
            )

    def test_an_ai_can_go_from_nothing_to_a_live_definition(self) -> None:
        now = int(time.time() * 1000)
        self.logs.lines = [
            (now - 600_000, '{"at": "start", "job": "a"}'),
            (now - 599_500, '{"at": "done", "job": "a"}'),
            (now - 500_000, '{"at": "start", "job": "b"}'),
        ]
        found = self.use("sample", node=NODE, limit=1)["records"]
        self.assertEqual(found[0]["fields"]["job"], "a")

        draft = self.use("save_draft", name="jobs", yaml=jobs(expect="end"))
        self.assertIn("end is not defined", draft["problem"])
        self.assertTrue(
            self.use("save_draft", name="jobs", yaml=jobs())["valid"]
        )

        tried = self.use("try_draft", name="jobs", last="30m")
        self.assertTrue(tried["complete"])
        self.assertEqual([item["thing"] for item in tried["examples"]], ["b"])
        self.assertEqual(self.use("events"), [])

        self.assertEqual(self.use("publish", name="jobs")["live"], 1)
        self.service.cycle()
        bad = self.use("events", level="bad", current=True)
        self.assertEqual([item["thing"] for item in bad], ["b"])
        self.assertTrue(self.use("status")["healthy"])
        self.assertIsNone(self.use("stop", name="jobs")["live"])

    def test_an_answer_is_never_too_much_to_read(self) -> None:
        now = int(time.time() * 1000)
        self.logs.lines = [
            (now - 600_000 + at, json.dumps({"at": "start", "job": str(at)}))
            for at in range(30)
        ]
        self.use("save_draft", name="jobs", yaml=jobs())
        tried = self.use("try_draft", name="jobs")
        self.assertEqual(tried["findings_by_rule"]["jobs.finishes bad"], 30)
        self.assertEqual(
            [item["thing"] for item in tried["examples"]],
            ["25", "26", "27", "28", "29"],
        )

        self.logs.lines = [(now - 1000, "x" * 100_000)]
        self.assertIn("too long", self.mistake("sample", node=NODE))

    def test_mistakes_are_explained(self) -> None:
        for message, tool, arguments in (
            ("Missing settings: name", "publish", {}),
            ("Unknown settings: extra", "status", {"extra": 1}),
            ("name: Use an identifier", "publish", {"name": "My jobs"}),
            ("jobs has no draft", "publish", {"name": "jobs"}),
            ("limit: Use a whole", "sample", {"node": NODE, "limit": 99}),
            ("Use a whole number", "sample", {"node": NODE, "last": "1d"}),
            (
                "on line 2",
                "save_draft",
                {"name": "a", "yaml": "a: 1\nb: c: d"},
            ),
            ("topic: Use one of", "guide", {"topic": "../README"}),
        ):
            with self.subTest(message):
                self.assertIn(message, self.mistake(tool, **arguments))

    def test_a_failure_says_nothing_private(self) -> None:
        self.definitions.close()

        with self.assertLogs("monitor.tools"):
            said = self.mistake("list_definitions")

        self.assertEqual(said, "The monitor's saved data can't be read")

    def test_the_guides_are_there(self) -> None:
        for topic in ("definitions", "nodes"):
            answer = self.ask(
                "tools/call", name="guide", arguments={"topic": topic}
            )
            text = answer["result"]["content"][0]["text"]
            self.assertTrue(text.startswith("# "))


if __name__ == "__main__":
    unittest.main()
