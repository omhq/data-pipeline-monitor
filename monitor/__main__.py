import argparse
import sys
from contextlib import closing
from pathlib import Path
from typing import Any

from collector.execution import CollectionError
from engine.records import LEVELS
from nodes.workbench import Workbench
from observations.configuration import InvalidConfiguration
from observations.console import configure_logging, write_json
from observations.yaml import parse_yaml

from . import events, mcp, service, status
from .access import Access, load_access
from .connectors import SavedConnectors
from .definitions import Definitions
from .status import DATA
from .tools import Tools, past

CONFIGURATION = Path("/config")
# Only writable for connect and disconnect, in a container of their own.
APPROVALS = Path("/access")


def parser() -> argparse.ArgumentParser:
    found = argparse.ArgumentParser(prog="monitor")
    commands = found.add_subparsers(dest="command", required=True)

    def add(command: str, meaning: str) -> argparse.ArgumentParser:
        return commands.add_parser(command, help=meaning, description=meaning)

    add("run", "Follow every live definition until stopped")
    add("settings", "Check settings.yaml")
    add("status", "Say if the monitor is healthy")
    add("mcp", "Let an AI write definitions, over stdin and stdout")

    listing = add("events", "List the newest events")
    listing.add_argument("--level", action="append", choices=LEVELS)
    listing.add_argument("--pipeline")
    listing.add_argument("--thing", help="The ID or label of one thing")
    listing.add_argument("--limit", type=int, default=20)
    listing.add_argument(
        "--current", action="store_true", help="Leave out what was fixed"
    )

    add("connectors", "List every connector, and which definitions use it")
    connect = add("connect", "Save the YAML on stdin as a connector")
    connect.add_argument("name")
    disconnect = add("disconnect", "Delete a connector that nothing uses")
    disconnect.add_argument("name")

    add("readers", "List the ways to read, and the connectors")
    sample = add("sample", "Read a few records from the node on stdin")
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

        return definitions.try_out(args.name, *past(args.last))


def with_connectors(
    args: argparse.Namespace, access: Access, definitions: Definitions
) -> Any:
    saved = SavedConnectors(APPROVALS)

    if args.command == "connectors":
        return [
            {
                "name": name,
                "used_by": definitions.users(name),
                "settings": parse_yaml(yaml),
            }
            for name, yaml in saved.saved().items()
        ]
    if args.command == "disconnect":
        users = definitions.users(args.name)

        if access.uses(args.name):
            users.append("settings.yaml")
        if users:
            raise InvalidConfiguration(
                f"{args.name} is still used by {', '.join(users)}"
            )

        saved.remove(args.name)
        return {"name": args.name, "deleted": True}

    saved.save(args.name, sys.stdin.read())
    return {
        "name": args.name,
        "saved": True,
        "allows": access.approved.connectors[args.name].allows(),
        # Taking access away is always possible, so say what it stops.
        "definitions_refused": definitions.refused(),
        "settings_refused": access.problem(),
    }


def answer(args: argparse.Namespace) -> Any:
    if args.command == "status":
        return status.read_status(DATA)
    if args.command == "events":
        return events.read_events(
            DATA,
            args.limit,
            args.level or LEVELS,
            args.pipeline,
            args.thing,
            current=args.current,
        )

    access = load_access(CONFIGURATION, APPROVALS)
    workbench = Workbench(access.approved)

    if args.command == "settings":
        if problem := access.problem():
            raise InvalidConfiguration(f"settings.yaml: {problem}")

        return {"settings": "valid"}
    if args.command in ("connectors", "connect", "disconnect"):
        with closing(Definitions(DATA, workbench)) as definitions:
            return with_connectors(args, access, definitions)
    if args.command == "readers":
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
            service.run(CONFIGURATION, APPROVALS, DATA)
        elif args.command == "mcp":
            access = load_access(CONFIGURATION, APPROVALS)
            workbench = Workbench(access.approved)

            with closing(Definitions(DATA, workbench)) as definitions:
                mcp.serve(
                    Tools(definitions, DATA), sys.stdin.buffer, sys.stdout
                )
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
