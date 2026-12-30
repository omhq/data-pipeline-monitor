import argparse
from collections.abc import Sequence
from contextlib import closing
from pathlib import Path

from observations.console import write_json

from . import pool, state


def main(arguments: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="events", description="List recent monitoring events."
    )
    parser.add_argument("--state", type=Path, default=state.DIRECTORY)
    parser.add_argument(
        "--level",
        action="append",
        choices=pool.LEVELS,
        help="Repeat to select several levels; defaults to all",
    )
    parser.add_argument("--subject", help="A pipeline ID or source name")
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument(
        "--details", action="store_true", help="Include recorded evidence"
    )
    args = parser.parse_args(arguments)

    if not 1 <= args.limit <= 1000:
        parser.error("--limit must be between 1 and 1000")

    path = args.state / pool.FILENAME

    if not path.exists():
        return

    with closing(pool.connect(path, readonly=True)) as database:
        found = pool.recent(
            database, args.limit, args.level or pool.LEVELS, args.subject
        )

    for stored in reversed(found):
        event = stored.event
        record: dict[str, object] = {
            "id": event.identifier,
            "level": event.level,
            "kind": event.kind,
            "subject": event.subject,
            "detected_at": event.detected_at,
            "summary": event.summary,
        }

        if args.details:
            record["details"] = event.details

        write_json(record)


if __name__ == "__main__":
    main()
