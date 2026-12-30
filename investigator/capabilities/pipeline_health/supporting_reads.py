from dataclasses import replace
from typing import TYPE_CHECKING, Any

from legacy_monitor.pipeline_health.evidence import Target

if TYPE_CHECKING:
    from tool_boundary.models import ApprovedAction


def permits(target: Target, tool: str, arguments: dict[str, Any]) -> bool:
    """Allow a cloud read only for the exact location a check resolved."""
    location = target.location

    if target.adapter == "s3_object":
        if tool == "search_log_events":
            return True
        if tool not in {"read_s3_object", "list_s3_objects"}:
            return False

        field = "key" if tool == "read_s3_object" else "prefix"
        return (
            arguments.get("bucket") == location["bucket"]
            and arguments.get(field) == location["key"]
        )

    return (
        target.adapter == "collected_events"
        and tool == "search_log_events"
        and location["connector"] == "cloudwatch_logs"
        and arguments.get("log_group") == location["location"]
    )


def constrain(target: Target, action: ApprovedAction) -> ApprovedAction:
    if target.adapter == "s3_object" and action.operation == "ListObjectsV2":
        return replace(
            action,
            exact_key=str(action.parameters["Prefix"]),
            key_prefix=None,
        )

    return action
