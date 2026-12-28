import argparse
import json
import logging
import os
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import Any

from observations import store
from observations.console import configure_logging
from observations.files import exclusive_lock, install_bytes
from observations.models import Reader

from .audit import CollectionAudit
from .collection import collect_source
from .definition import feeds
from .reader import ConnectorReader
from .registered import CONNECTORS

LOGGER = logging.getLogger(__name__)


def poll(
    compiled: dict[str, Any],
    database: sqlite3.Connection,
    now: int,
    reader: Reader,
) -> dict[str, dict[str, Any]]:
    with database:
        store.prune(database, now)

    results = {}

    for feed in feeds(compiled):
        state = collect_source(database, feed, reader, now)
        results[feed.source.key] = {
            key: state[key]
            for key in (
                "status",
                "cursor_ms",
                "next_poll_at",
                "last_error",
                "pages_read",
                "events_read",
                "events_added",
            )
        }
        results[feed.source.key]["aliases"] = list(feed.aliases)

    return results


def main() -> None:
    configure_logging()
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--validate-only", action="store_true")
    args = parser.parse_args()
    connectors = CONNECTORS.configure(json.loads(args.config.read_text()))
    compiled = json.loads(args.plan.read_text())

    for feed in feeds(compiled):
        connectors.authorize(feed.source)

    if args.validate_only:
        LOGGER.info("Collection plan is valid.")
        return

    os.umask(0o027)
    args.state.mkdir(parents=True, exist_ok=True)

    with exclusive_lock(args.state / ".poll.lock") as acquired:
        if not acquired:
            return

        with closing(store.connect(args.state / store.FILENAME)) as database:
            reader = ConnectorReader(
                connectors,
                CollectionAudit(args.state / "collection-audit.jsonl"),
            )
            sources = poll(compiled, database, int(time.time()), reader)

        completed_at = int(time.time())

        for source in sources.values():
            source["lag_seconds"] = max(
                0, completed_at - source["cursor_ms"] / 1000
            )

        status = {"completed_at": completed_at, "sources": sources}
        install_bytes(
            args.state / "last-poll.json",
            json.dumps(status).encode(),
            0o640,
        )
        LOGGER.info("Collector poll completed. %s", json.dumps(status))


if __name__ == "__main__":
    main()
