import json
import logging
import os
import time
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from typing import Any, NamedTuple

import boto3
from botocore.config import Config

from pipeline.logging_config import configure_logging, log_event

LOGGER = logging.getLogger(__name__)
UPLOADS_AT_ONCE = 32
# One file in every hundred is never written, and another has half its rows.
CYCLE = 100
LOST = 0
SHORT = 50


class File(NamedTuple):
    name: str
    case: str
    key: str


def report(event: str, message: str, **details: object) -> None:
    log_event(
        LOGGER,
        {
            "pipeline": "mock-volume",
            "event": event,
            "message": message,
            **details,
        },
    )


def plan_files(minute: datetime, count: int) -> list[File]:
    """Name this minute's files. The cases carry on from minute to minute."""
    first = int(minute.timestamp()) // 60 * count
    cases = {LOST: "lost", SHORT: "short"}

    files = []

    for number in range(count):
        name = f"{minute:%Y%m%dT%H%M}-{number:04}"
        files.append(
            File(
                name,
                cases.get((first + number) % CYCLE, "normal"),
                # A folder for each hour keeps every listing short.
                f"output/{minute:%Y-%m-%dT%H}/{name}.json",
            )
        )

    return files


def make_body(minute: datetime, rows: int) -> bytes:
    ordered_at = minute.strftime("%Y-%m-%dT%H:%M:00Z")
    records = [
        {
            "record_id": number,
            "customer_id": f"customer-{number}",
            "ordered_at": ordered_at,
            "amount": number * 10,
        }
        for number in range(1, rows + 1)
    ]
    return json.dumps(records).encode()


def make_files(
    minute: datetime, count: int, rows: int, put: Callable[[str, bytes], None]
) -> dict[str, int]:
    """Say which files are coming, then write all but the lost ones."""
    started = time.monotonic()
    files = plan_files(minute, count)
    bodies = {
        "normal": make_body(minute, rows),
        "short": make_body(minute, rows // 2),
    }

    for file in files:
        report(
            "file_planned", "This file is coming.", file=file.name, rows=rows
        )

    def write(file: File) -> str:
        if file.case == "lost":
            return "lost"

        try:
            put(file.key, bodies[file.case])
        except Exception as error:
            report(
                "upload_failed",
                "Could not write this file.",
                file=file.name,
                error_type=type(error).__name__,
            )
            return "failed"

        return file.case

    with ThreadPoolExecutor(UPLOADS_AT_ONCE) as pool:
        results = Counter(pool.map(write, files))

    counts = {
        case: results[case] for case in ("normal", "short", "lost", "failed")
    }
    report(
        "run_finished",
        "Finished writing this minute's files.",
        **counts,
        seconds=round(time.monotonic() - started, 1),
    )
    return counts


def handler(event: dict[str, Any], context: object) -> dict[str, int]:
    configure_logging()

    minute = datetime.fromisoformat(event["scheduled_at"]).astimezone(UTC)
    bucket = os.environ["BUCKET"]
    client = boto3.client(
        "s3", config=Config(max_pool_connections=UPLOADS_AT_ONCE)
    )

    def put(key: str, body: bytes) -> None:
        client.put_object(
            Bucket=bucket, Key=key, Body=body, ContentType="application/json"
        )

    return make_files(
        minute,
        int(os.environ["FILES_PER_MINUTE"]),
        int(os.environ["ROWS_PER_FILE"]),
        put,
    )
