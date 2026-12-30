import argparse
import sys
import time
from contextlib import closing
from pathlib import Path
from typing import Any

from collector.execution import CollectionError
from engine.records import LEVELS
from nodes.workbench import Workbench
from observations.configuration import InvalidConfiguration, duration
from observations.console import configure_logging, write_json
from observations.yaml import parse_yaml

from . import events, service
from .access import load_access
from .definitions import Definitions

CONFIGURATION = Path("/config")
DATA = Path("/data")
MAX_LAST_SECONDS = 31 * 86400


def parser() -> argparse.ArgumentParser:
    found = argparse.ArgumentParser(prog="monitor")
    commands = found.add_subparsers(dest="command", required=True)

    def add(command: str, meaning: str) -> argparse.ArgumentParser:
        return commands.add_parser(command, help=meaning, description=meaning)

    add("run", "Follow every live definition until stopped")
    add("access", "Check access.yaml and list what it allows")
    add("status", "Say if the monitor is healthy")
    add("running", "Exit with 0 if the monitor is running")

    listing = add("events", "List the newest events")
    listing.add_argument("--level", action="append", choices=LEVELS)
    listing.add_argument("--pipeline")
    listing.add_argument("--thing", help="The ID or label of one thing")
    listing.add_argument("--limit", type=int, default=20)
    listing.add_argument(
        "--current", action="store_true", help="Leave out what was fixed"
    )

    add("nodes", "List every kind of source and connection")
    sample = add("sample", "Read a few records from the source on stdin")
    sample.add_argument("--last", default="1h")
    sample.add_argument("--limit", type=int, default=5)

    add("definitions", "List every definition")
    draft = add("draft", "Save the YAML on stdin as a draft, and check it")
    draft.add_argument("name")
    discard = add("discard", "Throw a draft away")
    discard.add_argument("name")
    trial = add("try", "Run a draft over past time. Nothing is saved")
    trial.add_argument("name")
    trial.add_argument("--last", default="6h")
    publish = add("publish", "Make a draft live")
    publish.add_argument("name")
    publish.add_argument(
        "--version", type=int, help="Go back to this version instead"
    )
    stop = add("stop", "Stop following a definition")
    stop.add_argument("name")
    show = add("show", "Show the YAML of a definition")
    show.add_argument("name")
    show.add_argument("--version", type=int)
    return found


def past(value: str) -> tuple[int, int]:
    """Return the start and end of the time before now."""
    end_ms = int(time.time() * 1000)
    return end_ms - duration(value, 60, MAX_LAST_SECONDS) * 1000, end_ms


def with_definitions(
    args: argparse.Namespace, workbench: Workbench
) -> dict[str, Any] | list[dict[str, Any]]:
    with closing(Definitions(DATA, workbench)) as definitions:
        if args.command == "definitions":
            return definitions.overview()
        if args.command == "draft":
            return definitions.save_draft(args.name, sys.stdin.read())
        if args.command == "discard":
            return definitions.discard(args.name)
        if args.command == "publish":
            return definitions.publish(args.name, args.version)
        if args.command == "stop":
            return definitions.stop(args.name)
        if args.command == "show":
            return definitions.show(args.name, args.version)

        found = definitions.show(args.name)

    start_ms, end_ms = past(args.last)
    return {
        "name": found["name"],
        "tried": found["showing"],
        **workbench.try_out(parse_yaml(found["yaml"]), start_ms, end_ms),
    }


def answer(args: argparse.Namespace) -> Any:
    if args.command == "status":
        return service.read_status(DATA)
    if args.command == "events":
        return events.read_events(
            DATA,
            args.limit,
            args.level or LEVELS,
            args.pipeline,
            args.thing,
            current=args.current,
        )

    workbench = Workbench(load_access(CONFIGURATION).connections)

    if args.command == "access":
        return {
            "access": "valid",
            "connections": workbench.connections.describe(),
        }
    if args.command == "nodes":
        return workbench.describe()
    if args.command == "sample":
        return workbench.sample(
            parse_yaml(sys.stdin.read()), *past(args.last), args.limit
        )

    return with_definitions(args, workbench)


def main() -> None:
    configure_logging()
    commands = parser()
    args = commands.parse_args()

    if not 1 <= getattr(args, "limit", 1) <= 1000:
        commands.error("--limit must be between 1 and 1000")

    try:
        if args.command == "run":
            service.run(CONFIGURATION, DATA)
        elif args.command == "running":
            sys.exit(0 if service.is_running(DATA) else 1)
        elif args.command == "events":
            # One event on each line reads best in a terminal.
            for item in answer(args):
                write_json(item)
        elif args.command == "show":
            sys.stdout.write(answer(args)["yaml"])
        else:
            write_json(answer(args), indent=2)
    except (InvalidConfiguration, CollectionError) as error:
        raise SystemExit(f"Problem: {error}") from None


if __name__ == "__main__":
    main()
