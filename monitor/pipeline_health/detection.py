from collections.abc import Mapping
from typing import Any

from monitor.pool import Level, MonitorEvent

LEVELS: dict[str, Level] = {
    "pass": "good",
    "unknown": "warning",
    "fail": "bad",
}
OUTCOMES = {
    "pass": "evidence is present",
    "unknown": "evidence could not be confirmed",
    "fail": "evidence is missing after the deadline",
}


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
    outcome = "evidence arrived late" if recovered else OUTCOMES[status]

    return MonitorEvent(
        identifier=f"{result['check_id']}-{status}",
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
