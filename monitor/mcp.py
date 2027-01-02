import json
from pathlib import Path
from typing import IO, Any

from .tools import ToolError, Tools

SERVER = {"name": "data-pipeline-monitor", "version": "1"}
INSTRUCTIONS = Path(__file__).with_name("instructions.txt")
MAX_MESSAGE_BYTES = 1024 * 1024

# Newer clients name the protocol in every request. Older ones agree on it
# first, with a request called initialize.
CURRENT = ("2026-07-28",)
OLDER = ("2025-11-25", "2025-06-18", "2024-11-05")
META = "io.modelcontextprotocol"
# What the server offers never changes while it runs.
LASTING = {"ttlMs": 3_600_000, "cacheScope": "private"}

NOT_JSON = -32700
NOT_A_REQUEST = -32600
NO_SUCH_METHOD = -32601
WRONG_PARAMETERS = -32602
WRONG_VERSION = -32022


class Refused(Exception):
    """A request that the protocol does not allow."""

    def __init__(self, code: int, message: str, data: object = None) -> None:
        self.error = {"code": code, "message": message}

        if data is not None:
            self.error["data"] = data

        super().__init__(message)


def serve(tools: Tools, incoming: IO[bytes], outgoing: IO[str]) -> None:
    """Answer one message on each line until the client goes away."""
    while line := incoming.readline(MAX_MESSAGE_BYTES + 1):
        if len(line) > MAX_MESSAGE_BYTES:
            # The rest of it can't be told apart from the next message.
            reply(outgoing, None, error=too_long())
            return

        answer_line(tools, line, outgoing)


def too_long() -> dict[str, Any]:
    return Refused(NOT_A_REQUEST, "The message is too long").error


def answer_line(tools: Tools, line: bytes, outgoing: IO[str]) -> None:
    try:
        message = json.loads(line)
    except ValueError, RecursionError:
        reply(outgoing, None, error=Refused(NOT_JSON, "Not JSON").error)
        return

    if type(message) is not dict or type(message.get("method")) is not str:
        error = Refused(NOT_A_REQUEST, "Not a request").error
        reply(outgoing, None, error=error)
        return
    if "id" not in message:
        # A notification. None of them needs anything done.
        return

    try:
        result = answer(tools, message["method"], message.get("params", {}))
    except Refused as refused:
        reply(outgoing, message["id"], error=refused.error)
    else:
        result = {
            "resultType": "complete",
            "_meta": {f"{META}/serverInfo": SERVER},
            **result,
        }
        reply(outgoing, message["id"], result=result)


def reply(outgoing: IO[str], identifier: object, **outcome: object) -> None:
    message = {"jsonrpc": "2.0", "id": identifier, **outcome}
    outgoing.write(json.dumps(message) + "\n")
    outgoing.flush()


def answer(tools: Tools, method: str, parameters: object) -> dict[str, Any]:
    if type(parameters) is not dict:
        raise Refused(WRONG_PARAMETERS, "params must be an object")

    check_version(parameters)

    match method:
        case "initialize":
            return welcome(parameters.get("protocolVersion"))
        case "server/discover":
            return {
                "supportedVersions": list(CURRENT),
                "capabilities": {"tools": {}},
                "instructions": INSTRUCTIONS.read_text(),
                **LASTING,
            }
        case "ping":
            return {}
        case "tools/list":
            return {"tools": tools.describe(), **LASTING}
        case "tools/call":
            return call(tools, parameters)
        case _:
            raise Refused(NO_SUCH_METHOD, "Method not found")


def check_version(parameters: dict[str, Any]) -> None:
    meta = parameters.get("_meta")
    wanted = (
        meta.get(f"{META}/protocolVersion") if type(meta) is dict else None
    )

    if wanted is not None and wanted not in CURRENT:
        raise Refused(
            WRONG_VERSION,
            "Unsupported protocol version",
            {"supported": list(CURRENT), "requested": wanted},
        )


def welcome(wanted: object) -> dict[str, Any]:
    return {
        "protocolVersion": wanted if wanted in OLDER else OLDER[0],
        "capabilities": {"tools": {}},
        "serverInfo": SERVER,
        "instructions": INSTRUCTIONS.read_text(),
    }


def call(tools: Tools, parameters: dict[str, Any]) -> dict[str, Any]:
    """Run a tool. A mistake is an answer too, so that the AI can fix it."""
    identifier = parameters.get("name")
    arguments = parameters.get("arguments")

    if type(identifier) is not str or identifier not in tools.tools:
        raise Refused(WRONG_PARAMETERS, "Unknown tool")
    if arguments is None:
        arguments = {}
    if type(arguments) is not dict:
        raise Refused(WRONG_PARAMETERS, "arguments must be an object")

    try:
        shown = tools.call(identifier, arguments)
        failed = False
    except ToolError as error:
        shown, failed = str(error), True

    return {
        "content": [{"type": "text", "text": shown}],
        "isError": failed,
    }
