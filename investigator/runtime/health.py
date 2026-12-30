import json
import logging
import shutil
import sqlite3
import subprocess
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Any

from legacy_monitor import state
from observations.console import configure_logging

from .services import MONITOR_TIMERS, hermes_enabled

ROOT = Path("/srv/hermes-lab")
STALE_SECONDS = 600
LOGGER = logging.getLogger(__name__)


def backup_fresh(operations: dict[str, Any]) -> bool:
    cache = ROOT / "ops/backup-health.json"
    value = json.loads(cache.read_text()) if cache.exists() else {}

    if time.time() - value.get("checked_at", 0) > 3600:
        response = subprocess.run(
            [
                "aws",
                "backup",
                "list-recovery-points-by-backup-vault",
                "--region",
                operations["region"],
                "--backup-vault-name",
                operations["backup_vault"],
                "--output",
                "json",
                "--no-cli-pager",
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        )

        points = json.loads(response.stdout)["RecoveryPoints"]
        dates = [
            datetime.fromisoformat(
                p["CreationDate"].replace("Z", "+00:00")
            ).timestamp()
            for p in points
            if p.get("Status") == "COMPLETED"
        ]
        value = {
            "checked_at": int(time.time()),
            "last_backup_at": max(dates, default=0),
        }

        cache.write_text(json.dumps(value))

    return time.time() - value["last_backup_at"] < 36 * 3600


def active(unit: str) -> bool:
    return (
        subprocess.run(["systemctl", "is-active", "--quiet", unit]).returncode
        == 0
    )


def heartbeat(path: Path, name: str, issues: list[str]) -> dict[str, Any]:
    """Read a job's last status, reporting it when missing or stale."""
    try:
        value = json.loads(path.read_text())

        if time.time() - value["completed_at"] > STALE_SECONDS:
            issues.append(f"{name}_stale")
    except OSError, ValueError, KeyError, TypeError:
        issues.append(f"{name}_heartbeat_missing")
        return {}

    return value


def monitor_issues() -> list[str]:
    issues = [
        unit.removeprefix("hermes-lab-")
        .removesuffix(".timer")
        .replace("-", "_")
        + "_timer_stopped"
        for unit in MONITOR_TIMERS
        if not active(unit)
    ]
    poll = heartbeat(state.DIRECTORY / "last-poll.json", "poller", issues)

    if any(
        source.get("status") != "ready"
        for source in poll.get("sources", {}).values()
    ):
        issues.append("collector_source_degraded")

    rules = heartbeat(
        state.DIRECTORY / "last-log-rules.json", "log_rules", issues
    )

    if rules and rules.get("status") not in {"ready", "disabled"}:
        issues.append("log_rules_degraded")

    checks = heartbeat(
        state.DIRECTORY / "last-pipeline-health.json",
        "pipeline_health",
        issues,
    )

    if checks.get("check_errors", 0):
        issues.append("pipeline_health_checks_failed")

    return issues


def agent_issues() -> list[str]:
    issues = []

    if not active("hermes-lab-executor.service"):
        issues.append("executor_stopped")
    if not active("hermes-lab-investigation.timer"):
        issues.append("investigation_timer_stopped")

    for name in ("hermes-lab-tools", "hermes-lab-runtime"):
        response = subprocess.run(
            ["docker", "inspect", "--format", "{{json .State}}", name],
            capture_output=True,
            text=True,
            timeout=10,
        )
        container = (
            json.loads(response.stdout) if response.returncode == 0 else {}
        )

        if (
            not container.get("Running")
            or container.get("Health", {}).get("Status") == "unhealthy"
        ):
            issues.append(name + "_stopped")

    worker = heartbeat(
        ROOT / "findings/last-investigation.json", "investigation", issues
    )

    if worker.get("event_intake") == "failed":
        issues.append("event_intake_failed")

    database = ROOT / "findings/incidents.sqlite3"

    if database.exists():
        with closing(
            sqlite3.connect(f"file:{database}?mode=ro", uri=True)
        ) as ledger:
            exhausted = ledger.execute(
                """
                SELECT COUNT(*) FROM incidents
                WHERE status = 'exhausted' AND detected_at > ?
                """,
                (int(time.time()) - 86400,),
            ).fetchone()[0]

        if exhausted:
            issues.append("investigations_exhausted")

    return issues


def healthy() -> dict[str, Any]:
    issues = []

    if shutil.disk_usage(ROOT).free < 1024**3:
        issues.append("low_disk")

    enabled = (ROOT / "ops/enabled").exists()

    if enabled:
        issues.extend(monitor_issues())

        if hermes_enabled():
            issues.extend(agent_issues())

    return {
        "healthy": not issues,
        "mode": "running" if enabled else "paused",
        "issues": issues,
        "checked_at": int(time.time()),
    }


def main() -> None:
    configure_logging()

    operations = json.loads((ROOT / "operations.json").read_text())
    local = Path("/etc/hermes-lab/local-runtime").exists()

    try:
        result = healthy()

        if not local and not backup_fresh(operations):
            result["healthy"] = False
            result["issues"].append("backup_older_than_36_hours")
    except Exception:
        result = {
            "healthy": False,
            "issues": ["health_check_failed"],
            "checked_at": int(time.time()),
        }

    (ROOT / "ops/health.json").write_text(json.dumps(result))

    LOGGER.log(
        logging.INFO if result["healthy"] else logging.WARNING,
        "Health check completed. %s",
        json.dumps(result),
    )

    if local:
        return

    data = [
        {
            "MetricName": "Healthy",
            "Dimensions": [
                {"Name": "InstanceId", "Value": operations["instance_id"]}
            ],
            "Value": int(result["healthy"]),
            "Unit": "Count",
        }
    ]

    sent = subprocess.run(
        [
            "aws",
            "cloudwatch",
            "put-metric-data",
            "--region",
            operations["region"],
            "--namespace",
            "HermesLab/PipelineLab",
            "--metric-data",
            json.dumps(data),
        ],
        capture_output=True,
        timeout=30,
    )

    if sent.returncode:
        raise SystemExit("Health metric delivery failed")


if __name__ == "__main__":
    main()
