import json
import logging
import sqlite3
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from collector.execution import CollectionError
from engine.records import LEVELS
from engine.store import StoreError
from observations.configuration import InvalidConfiguration, duration, name
from observations.settings import Setting, choice, read_settings, text
from observations.yaml import parse_yaml

from . import events, status
from .definitions import Definitions

LOGGER = logging.getLogger(__name__)
DOCS = Path(__file__).resolve().parents[1] / "docs"
GUIDES = {"definitions": "ENGINE.md", "nodes": "NODES.md"}
MAX_LAST_SECONDS = 31 * 86400
MAX_YAML = 200_000
# Shorter than most AI apps are willing to wait for one answer.
TRY_SECONDS = 45
# What an AI can take in at once.
MAX_ANSWER = 80_000
JSON_TYPES = {str: "string", int: "integer", bool: "boolean"}


class ToolError(Exception):
    """A tool could not do what was asked. The message says why."""


@dataclass(frozen=True)
class Tool:
    """One thing that an AI can do, with enough words to do it right."""

    name: str
    purpose: str
    run: Callable[[dict[str, Any]], object]
    arguments: tuple[Setting, ...] = ()
    # Whether it only looks, and whether it changes what is being followed.
    reads: bool = True
    affects_live: bool = False

    def describe(self) -> dict[str, Any]:
        """Describe it the way that MCP asks for."""
        described = [item.describe() for item in self.arguments]
        return {
            "name": self.name,
            "description": self.purpose,
            "inputSchema": {
                "type": "object",
                "properties": {
                    item["name"]: {
                        "type": JSON_TYPES[type(item["example"])],
                        "description": item["meaning"],
                        "examples": [item["example"]],
                    }
                    for item in described
                },
                "required": [
                    item["name"] for item in described if item["required"]
                ],
                "additionalProperties": False,
            },
            "annotations": {
                "readOnlyHint": self.reads,
                "destructiveHint": self.affects_live,
            },
        }


def past(value: str) -> tuple[int, int]:
    """Return the start and end of the time before now."""
    end_ms = int(time.time() * 1000)
    return end_ms - duration(value, 60, MAX_LAST_SECONDS) * 1000, end_ms


def yaml_text(value: object) -> str:
    if type(value) is not str or not 1 <= len(value) <= MAX_YAML:
        raise InvalidConfiguration("Use YAML, as text")

    return value


def whole_number(minimum: int, maximum: int) -> Callable[[object], int]:
    def read(value: object) -> int:
        if type(value) is not int or not minimum <= value <= maximum:
            raise InvalidConfiguration(
                f"Use a whole number from {minimum} to {maximum}"
            )

        return value

    return read


def yes_or_no(value: object) -> bool:
    if type(value) is not bool:
        raise InvalidConfiguration("Use true or false")

    return value


def optional[T](read: Callable[[object], T]) -> Callable[[object], T | None]:
    return lambda value: None if value is None else read(value)


NAME = Setting("name", "The name of the definition.", name, "orders")
VERSION = Setting(
    "version",
    "A published version. Leave out for the draft.",
    optional(whole_number(1, 1_000_000)),
    1,
    None,
)


def last(default: str) -> Setting:
    return Setting(
        "last",
        "How far back to look, in s, m, or h. At most 744h.",
        text,
        "30m",
        default,
    )


class Tools:
    """Everything an AI needs to write, test, and publish a definition.

    Nothing here can change what a person has approved.
    """

    def __init__(self, definitions: Definitions, directory: Path) -> None:
        self.definitions = definitions
        self.directory = directory
        self.tools = {
            tool.name: tool for tool in (*self.looking(), *self.changing())
        }

    def describe(self) -> list[dict[str, Any]]:
        return [tool.describe() for tool in self.tools.values()]

    def call(self, identifier: str, arguments: Mapping[str, Any]) -> str:
        """Run one tool, and explain any mistake."""
        tool = self.tools[identifier]

        try:
            found = tool.run(read_settings(tool.arguments, dict(arguments)))
            # Dates from a database, and the like, are written as text.
            shown = (
                found if type(found) is str else json.dumps(found, default=str)
            )
        except (InvalidConfiguration, CollectionError) as error:
            raise ToolError(str(error)) from None
        except (OSError, StoreError, sqlite3.Error) as error:
            LOGGER.warning(
                "Tool failed. tool=%s error_type=%s",
                identifier,
                type(error).__name__,
            )
            raise ToolError("The monitor's saved data can't be read") from None
        except Exception as error:
            kind = type(error).__name__
            LOGGER.error(
                "Tool failed. tool=%s error_type=%s", identifier, kind
            )
            raise ToolError(f"Unexpected failure: {kind}") from None

        if len(shown) > MAX_ANSWER:
            raise ToolError("The answer is too long. Ask for less at once")

        return shown

    def looking(self) -> tuple[Tool, ...]:
        """List the tools that change nothing."""
        return (
            Tool(
                "guide",
                "Read how to write a definition. Read both guides first.",
                self.guide,
                (
                    Setting(
                        "topic",
                        "definitions for things, events, links, and rules. "
                        "nodes for where records come from.",
                        choice(*GUIDES),
                        "definitions",
                    ),
                ),
            ),
            Tool(
                "readers",
                "List the ways to read records with their settings, and the "
                "connectors that a person has approved, with what each one "
                "allows.",
                lambda _: self.definitions.workbench.describe(),
            ),
            Tool(
                "sample",
                "Read a few real records from one node, to see their fields. "
                "Do this before writing events and rules.",
                self.sample,
                (
                    Setting(
                        "node",
                        "The YAML of one node, without its name.",
                        yaml_text,
                        "connector: aws\ncloudwatch_logs: /app/worker",
                    ),
                    last("1h"),
                    Setting(
                        "limit",
                        "How many records, up to 50.",
                        whole_number(1, 50),
                        5,
                        5,
                    ),
                ),
            ),
            Tool(
                "list_definitions",
                "List every definition, with its versions, which one is "
                "live, and whether it has a draft.",
                lambda _: self.definitions.overview(),
            ),
            Tool(
                "show_definition",
                "Show the YAML of a definition: its draft, or else what is "
                "live, or the version you ask for.",
                lambda given: self.definitions.show(
                    given["name"], given["version"]
                ),
                (NAME, VERSION),
            ),
            Tool(
                "try_draft",
                "Run a draft over past time and say what it would have "
                "found. Nothing is saved or sent. It stops after about a "
                "minute, and complete is then false: ask for less time. "
                "findings_by_rule counts everything, and examples shows a "
                "few of each.",
                self.try_draft,
                (NAME, last("1h"), VERSION),
            ),
            Tool(
                "status",
                "Say if the monitor is healthy, how far each node of each "
                "live definition has been read, and what stops it.",
                lambda _: status.read_status(self.directory),
            ),
            Tool(
                "events",
                "List the newest events, oldest first. Each has a trace: "
                "what happened to the thing, step by step, with the values "
                "that the definition keeps.",
                self.events,
                (
                    Setting(
                        "level",
                        "Only good, warning, or bad ones.",
                        optional(choice(*LEVELS)),
                        "bad",
                        None,
                    ),
                    Setting(
                        "pipeline",
                        "Only this pipeline.",
                        optional(text),
                        "file_loader",
                        None,
                    ),
                    Setting(
                        "thing",
                        "Only this thing, by its ID or label.",
                        optional(text),
                        "orders-123.json",
                        None,
                    ),
                    Setting(
                        "current",
                        "Leave out what was fixed since.",
                        yes_or_no,
                        True,
                        False,
                    ),
                    Setting(
                        "limit",
                        "How many, up to 200.",
                        whole_number(1, 200),
                        20,
                        20,
                    ),
                ),
            ),
        )

    def changing(self) -> tuple[Tool, ...]:
        """List the tools that change a draft, or what is live."""
        return (
            Tool(
                "save_draft",
                "Save a definition as a draft, replacing its last draft, and "
                "say what is wrong with it. What is live does not change.",
                lambda given: self.definitions.save_draft(
                    given["name"], given["yaml"]
                ),
                (
                    NAME,
                    Setting(
                        "yaml",
                        "The whole definition.",
                        yaml_text,
                        "version: 1\nnodes: ...\npipelines: ...",
                    ),
                ),
                reads=False,
            ),
            Tool(
                "discard_draft",
                "Throw a draft away. What is live does not change.",
                lambda given: self.definitions.discard(given["name"]),
                (NAME,),
                reads=False,
            ),
            Tool(
                "publish",
                "Make the draft live, replacing the version that is live "
                "now. The monitor follows it within a minute and may email "
                "about what it finds, so use try_draft first. With version, "
                "go back to that version instead.",
                lambda given: self.definitions.publish(
                    given["name"], given["version"]
                ),
                (NAME, VERSION),
                reads=False,
                affects_live=True,
            ),
            Tool(
                "stop",
                "Stop following a definition. Its versions are kept, so it "
                "can be published again.",
                lambda given: self.definitions.stop(given["name"]),
                (NAME,),
                reads=False,
                affects_live=True,
            ),
        )

    def guide(self, given: dict[str, Any]) -> str:
        return (DOCS / GUIDES[given["topic"]]).read_text()

    def sample(self, given: dict[str, Any]) -> object:
        return self.definitions.workbench.sample(
            parse_yaml(given["node"]), *past(given["last"]), given["limit"]
        )

    def try_draft(self, given: dict[str, Any]) -> object:
        return self.definitions.try_out(
            given["name"],
            *past(given["last"]),
            number=given["version"],
            seconds=TRY_SECONDS,
        )

    def events(self, given: dict[str, Any]) -> object:
        level = given["level"]
        return events.read_events(
            self.directory,
            given["limit"],
            LEVELS if level is None else (level,),
            given["pipeline"],
            given["thing"],
            current=given["current"],
        )
