import argparse
import json
import os
import time
from contextlib import closing
from pathlib import Path

from monitor import pool
from observations import store
from observations.console import configure_logging
from observations.files import exclusive_lock, install_bytes

from .consumer import consume
from .definition import validate


def main() -> None:
    configure_logging()
    parser = argparse.ArgumentParser()
    parser.add_argument("--definition", type=Path, required=True)
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--validate-only", action="store_true")
    args = parser.parse_args()
    definition = validate(json.loads(args.definition.read_text()))
    plan = json.loads(args.plan.read_text())

    if args.validate_only:
        return

    os.umask(0o027)

    with exclusive_lock(args.state / ".log-rules.lock") as acquired:
        if not acquired:
            return

        path = args.state / store.FILENAME
        now = int(time.time())

        if not path.exists():
            status = {
                "status": "awaiting_collection",
                "records_processed": 0,
                "events_emitted": 0,
            }
        else:
            with (
                closing(store.connect(path)) as observations,
                closing(pool.connect(args.state / pool.FILENAME)) as events,
            ):
                with events:
                    pool.prune(events, now)

                status = consume(definition, plan, observations, events, now)

        status["completed_at"] = int(time.time())
        install_bytes(
            args.state / "last-log-rules.json",
            json.dumps(status).encode(),
            0o640,
        )


if __name__ == "__main__":
    main()
