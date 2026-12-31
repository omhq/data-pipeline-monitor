import json
from pathlib import Path
from typing import Any

from investigator.runtime.evidence import SessionEvidenceVerifier
from investigator.runtime.findings import FindingParser
from investigator.runtime.launch import run_once, stop_on_disconnect
from investigator.runtime.sessions import INCIDENT_SOCKET, InvestigationSession
from legacy_monitor.pipeline_health.presentation import describe_observation
from tool_boundary.catalog import ToolPackages

DEFAULT_OBJECTIVE = "Explain the unmet delivery expectation."


def investigate(row: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    event = json.loads(row["evidence"])
    result = describe_observation(event["result"])

    if (
        event["account_id"] != config["account_id"]
        or row["id"] != result["check_id"]
    ):
        raise ValueError("Pipeline-health source is no longer authorized")

    packages = ToolPackages.from_executor_config(config)
    settings = row["definition"]["investigation"]
    specification = {
        "pipeline_id": result["pipeline_id"],
        "expectation_id": result["expectation_id"],
        "occurrence": result["occurrence"],
        "source_scope": result["source"],
        "revision": result["revision"],
        "expected_source": {
            key: config[key]
            for key in ("account_id", "region", "bucket", "log_group")
        },
    }
    prompt = (
        (
            Path(__file__).parent
            / "skills/investigate_pipeline_health/SKILL.md"
        ).read_text()
        + "\nPipeline investigation instructions:\n"
        + settings.get("instructions", "None supplied.")
        + "\nConfigured investigation:\n"
        + json.dumps(
            {
                "incident_id": row["id"],
                "objective": settings.get("objective", DEFAULT_OBJECTIVE),
                "scope": specification,
                "authorized_tools": sorted(
                    packages.tools
                    & {
                        "list_pipeline_expectations",
                        "check_pipeline_expectations",
                        "get_pipeline_check_history",
                        "search_log_events",
                        "read_s3_object",
                        "list_s3_objects",
                    }
                ),
            }
        )
        + "\nOriginal check (retrieve history for citeable evidence):\n"
        + json.dumps(result)
    )

    with (
        stop_on_disconnect(),
        InvestigationSession(
            specification, control_socket=INCIDENT_SOCKET
        ) as session,
    ):
        stdout = run_once(session, prompt)
        finding = FindingParser(SessionEvidenceVerifier(session)).parse(
            stdout, row["id"]
        )
        session.check()
        return finding
