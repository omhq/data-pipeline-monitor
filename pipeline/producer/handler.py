import hashlib
import json
import logging
import os
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, NamedTuple, Protocol, TypedDict

import boto3

from pipeline.logging_config import configure_logging
from pipeline.logging_config import log_event as emit_event

LOGGER = logging.getLogger(__name__)
RECORD_COUNT = 20
REGIONS = ("north", "south", "east")
# One case for each last digit of the minute, so you know what comes next.
ROTATION = (
    "success",
    "too_few_rows",
    "success",
    "unusual_rows",
    "malformed",
    "success",
    "late",
    "missing_field",
    "suspicious_amount",
    "corrected",
)
ARCHIVED_MINUTE = 55
SCENARIOS = {*ROTATION, "archived"}
LATE_MINUTES = 7
CORRECTED_MINUTES = 8


class Delivery(NamedTuple):
    """One input file to write during this run."""

    scheduled_at: str
    scenario: str
    replace: bool = False


class LambdaContext(Protocol):
    """Only the request identifier is needed from the Lambda runtime."""

    aws_request_id: str


class ProducerContext(TypedDict):
    """Identifiers carried by producer progress events."""

    run_id: str
    attempt_id: str


def log_event(
    event_name: str,
    message: str,
    *,
    level: int = logging.INFO,
    **details: object,
) -> None:
    emit_event(
        LOGGER,
        {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "pipeline": "synthetic-producer",
            "component": "producer",
            "event": event_name,
            "message": message,
            **details,
        },
        level=level,
    )


def scenario_at(scheduled: datetime) -> str:
    if scheduled.minute == ARCHIVED_MINUTE:
        return "archived"

    return ROTATION[scheduled.minute % len(ROTATION)]


def due_deliveries(scheduled_at: str) -> list[Delivery]:
    """List this minute's file and any earlier one to deliver or fix now."""
    scheduled = datetime.fromisoformat(scheduled_at)
    late = scheduled - timedelta(minutes=LATE_MINUTES)
    corrected = scheduled - timedelta(minutes=CORRECTED_MINUTES)
    deliveries = [Delivery(scheduled_at, scenario_at(scheduled))]

    if scenario_at(late) == "late":
        deliveries.append(Delivery(minute_text(late), "success"))
    if scenario_at(corrected) == "corrected":
        deliveries.append(
            Delivery(minute_text(corrected), "success", replace=True)
        )

    return deliveries


def make_records(occurrence: str, scenario: str) -> list[dict[str, Any]]:
    """Build one file of orders with the chosen problem in it."""
    count = {"too_few_rows": 5, "unusual_rows": 30}.get(scenario, RECORD_COUNT)
    records: list[dict[str, Any]] = [
        {
            "record_id": number,
            "customer_id": f"customer-{number}",
            "email": f"customer-{number}@example.com",
            "region": REGIONS[number % len(REGIONS)],
            "ordered_at": occurrence,
            "paid": number % 4 != 0,
            "amount": number * 10,
        }
        for number in range(1, count + 1)
    ]

    # Every full file has one missing email, which the rules allow.
    if count > 10:
        records[10]["email"] = None

    if scenario == "malformed":
        records[2]["amount"] = "not-a-number"
    elif scenario == "missing_field":
        for record in records[3:6]:
            del record["customer_id"]
    elif scenario == "corrected":
        for record in records[:2]:
            record["ordered_at"] = "yesterday"
    elif scenario == "suspicious_amount":
        records[4]["amount"] = -50
    elif scenario == "archived":
        records[0]["archive"] = True

    return records


def produce(
    event: dict[str, Any],
    attempt_id: str,
    put_input: Callable[[str, list[dict[str, Any]]], bool],
) -> dict[str, Any]:
    """Write one predictable input file without processing it."""
    occurrence = event["scheduled_at"]

    if not isinstance(occurrence, str) or not occurrence:
        raise ValueError("A scheduled occurrence is required")

    scenario = event.get("scenario", "success")

    if scenario not in SCENARIOS:
        raise ValueError("Unsupported test scenario")

    run_id = hashlib.sha256(occurrence.encode()).hexdigest()[:24]
    context: ProducerContext = {"run_id": run_id, "attempt_id": attempt_id}
    key = f"input/{run_id}.json"

    log_event(
        "invocation_received",
        "Accepted scheduled producer invocation.",
        scheduled_at=occurrence,
        scenario=scenario,
        **context,
    )

    if scenario == "late":
        log_event(
            "input_delayed",
            "This file will be written by a later run.",
            **context,
        )
        return {
            **context,
            "input_key": key,
            "record_count": 0,
            "created": False,
        }

    records = make_records(occurrence, scenario)

    log_event(
        "input_generated",
        "Generated input records.",
        record_count=len(records),
        **context,
    )

    log_event(
        "input_write_started",
        "Uploading input file to S3.",
        key=key,
        **context,
    )

    try:
        created = put_input(key, records)
    except Exception as error:
        log_event(
            "input_write_failed",
            "Input upload failed.",
            level=logging.ERROR,
            status="failed",
            error_type=type(error).__name__,
            key=key,
            **context,
        )
        raise RuntimeError("Producer input upload failed") from None

    log_event(
        "input_written" if created else "input_already_exists",
        (
            "Finished uploading input file to S3."
            if created
            else "Input already exists; left the original file unchanged."
        ),
        key=key,
        **context,
    )

    result = {
        **context,
        "input_key": key,
        "record_count": len(records),
        "created": created,
    }

    log_event(
        "producer_finished",
        "Producer finished; downstream processing is asynchronous.",
        status="succeeded",
        **result,
    )

    return result


def minute_text(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:00Z")


def scheduled_minute(value: object) -> str:
    """Name each run by its minute, so its file name can be predicted."""
    if not isinstance(value, str):
        raise ValueError("A scheduled occurrence is required")

    return minute_text(datetime.fromisoformat(value))


def handler(
    event: dict[str, Any], context: LambdaContext | None
) -> dict[str, Any]:
    configure_logging()

    client = boto3.client("s3")
    bucket = os.environ["EVIDENCE_BUCKET"]

    def put_object(
        key: str, records: list[dict[str, Any]], **conditions: str
    ) -> bool:
        client.put_object(
            Bucket=bucket,
            Key=key,
            Body=json.dumps(records, sort_keys=True).encode(),
            ContentType="application/json",
            **conditions,
        )
        return True

    def create_input(key: str, records: list[dict[str, Any]]) -> bool:
        try:
            return put_object(key, records, IfNoneMatch="*")
        except Exception as error:
            response = getattr(error, "response", {})

            if response.get("Error", {}).get("Code") == "PreconditionFailed":
                return False

            raise

    attempt_id = context.aws_request_id if context else uuid.uuid4().hex
    scheduled_at = scheduled_minute(event.get("scheduled_at"))
    deliveries = (
        [Delivery(scheduled_at, event["scenario"])]
        if "scenario" in event
        else due_deliveries(scheduled_at)
    )
    results = [
        produce(
            {
                "scheduled_at": delivery.scheduled_at,
                "scenario": delivery.scenario,
            },
            attempt_id,
            put_object if delivery.replace else create_input,
        )
        for delivery in deliveries
    ]
    return {"deliveries": results}
