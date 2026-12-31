from collections.abc import Mapping
from typing import Any

from legacy_monitor.pool import Level, MonitorEvent

LEVELS: dict[str, Level] = {
    "pass": "good",
    "warn": "warning",
    "unknown": "warning",
    "fail": "bad",
}
OUTCOMES = {
    "pass": "evidence is present",
    "unknown": "evidence could not be confirmed",
    "fail": "evidence is missing after the deadline",
}
UNCONFIRMED = {
    "object_too_large": "the file is there but is too large to check",
    "object_contents_unavailable": (
        "the file is there but could not be opened"
    ),
}
MAX_SUMMARY_PROBLEMS = 3


def describe_outcome(result: dict[str, Any], *, recovered: bool) -> str:
    content = result.get("content")

    if content is None:
        if recovered:
            return "evidence arrived late"

        return UNCONFIRMED.get(result["reason"], OUTCOMES[result["status"]])

    if result["status"] == "pass":
        outcome = f"contents are as expected, rows: {content['rows']:,}"
        return outcome + (" (after an earlier problem)" if recovered else "")

    issues = content["problems"] or content["unusual"]
    shown = "; ".join(issues[:MAX_SUMMARY_PROBLEMS])
    hidden = len(issues) - MAX_SUMMARY_PROBLEMS
    return shown + (f"; and {hidden} more" if hidden > 0 else "")


def detect(
    result: dict[str, Any],
    account: str,
    investigation: Mapping[str, str],
    *,
    failed_before: bool,
) -> MonitorEvent | None:
    """Describe a settled check. Each delivery reports a status only once."""
    status = result["status"]

    if status == "pending":
        return None

    recovered = status == "pass" and failed_before
    outcome = describe_outcome(result, recovered=recovered)
    # A file that was missing can still arrive with bad contents.
    kind = f"{status}-content" if "content" in result else status

    return MonitorEvent(
        identifier=f"{result['check_id']}-{kind}",
        level=LEVELS[status],
        kind="delivery_check",
        subject=result["pipeline_id"],
        account=account,
        detected_at=result["observed_at"],
        summary=(
            f"{result['pipeline_id']} {result['expectation_id']} for "
            f"{result['occurrence']}: {outcome}"
        ),
        details={"recovered": recovered, "result": result},
        investigation=dict(investigation) or None,
    )
