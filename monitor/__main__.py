import argparse
import sys
from pathlib import Path

from collector.execution import CollectionError
from observations.configuration import InvalidConfiguration
from observations.console import configure_logging, write_json

from . import events, service
from .configurations import YAML_FILENAME
from .log_rules import preview

CONFIGURATION = Path("/config")
DATA = Path("/data")
COMMANDS = ("run", "check", "status", "running", "events", "try-rule")


def main() -> None:
    configure_logging()
    parser = argparse.ArgumentParser(prog="monitor")
    parser.add_argument("command", choices=COMMANDS)
    parser.add_argument("arguments", nargs=argparse.REMAINDER)
    args = parser.parse_args()

    if args.arguments and args.command not in ("events", "try-rule"):
        parser.error(f"{args.command} takes no options")

    try:
        if args.command == "run":
            service.run(CONFIGURATION, DATA)
        elif args.command == "check":
            service.load_settings(CONFIGURATION)
            write_json({"configuration": "valid"})
        elif args.command == "status":
            write_json(service.describe_status(DATA), indent=2)
        elif args.command == "running":
            sys.exit(0 if service.is_running(DATA) else 1)
        elif args.command == "events":
            events.main(["--state", str(DATA), *args.arguments])
        else:
            preview.main(
                [
                    "--definition",
                    str(CONFIGURATION / YAML_FILENAME),
                    *args.arguments,
                ]
            )
    except (InvalidConfiguration, CollectionError) as error:
        raise SystemExit(f"Configuration problem: {error}") from None


if __name__ == "__main__":
    main()
