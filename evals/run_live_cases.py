import argparse
import json
import sqlite3
import subprocess
import time
from contextlib import closing
from pathlib import Path
from typing import Any

from legacy_monitor import pool
from legacy_monitor import state as monitor_state
from observations.console import write_json

from .assessment import assess_finding

COLLECTOR_PYTHON = Path("/srv/hermes-lab/collector-venv-py314/bin/python")
MAX_POLLS = 15
POLL_WAIT_SECONDS = 15


def read_incident(findings: Path, run_id: str) -> dict[str, Any] | None:
    database_path = findings / "incidents.sqlite3"

    if not database_path.exists():
        return None

    with closing(
        sqlite3.connect(f"file:{database_path}?mode=ro", uri=True)
    ) as db:
        db.row_factory = sqlite3.Row
        row = db.execute(
            "SELECT * FROM incidents WHERE id=?", (run_id,)
        ).fetchone()

    return dict(row) if row else None


def run_command(command: list[str], code: Path, timeout: int) -> None:
    result = subprocess.run(
        command,
        cwd=code,
        capture_output=True,
        text=True,
        timeout=timeout,
    )

    if result.returncode:
        raise RuntimeError(f"{command[2]} failed; inspect host status")


def run_case(
    case: dict[str, Any],
    *,
    config: Path,
    collection_plan: Path,
    log_rules: Path,
    state: Path,
    findings: Path,
    code: Path,
    collector_python: Path = COLLECTOR_PYTHON,
) -> dict[str, Any]:
    """Wait for one attempt to finish; never retry an attempted case."""
    run_id = case["run_id"]
    row = read_incident(findings, run_id)

    if row and row["attempts"]:
        raise RuntimeError(
            "This case already consumed an attempt; use fresh fixtures"
        )

    collect = [
        str(collector_python),
        "-m",
        "collector.poll",
        "--config",
        str(config),
        "--plan",
        str(collection_plan),
        "--state",
        str(state),
    ]
    detect = [
        str(collector_python),
        "-m",
        "legacy_monitor.log_rules.cli",
        "--definition",
        str(log_rules),
        "--plan",
        str(collection_plan),
        "--state",
        str(state),
    ]
    # The worker queues new events before it looks for this case.
    investigate = [
        str(collector_python),
        "-m",
        "investigator.runtime.investigation_worker",
        "--config",
        str(config),
        "--findings",
        str(findings),
        "--events",
        str(state / pool.FILENAME),
        "--incident",
        run_id,
    ]

    for _ in range(MAX_POLLS):
        if not row:
            run_command(collect, code, 90)
            run_command(detect, code, 90)
        if not row or not row["attempts"]:
            run_command(investigate, code, 330)
            row = read_incident(findings, run_id)

        if row and row["attempts"] and row["status"] != "running":
            break

        # Allow the default two-minute interval and busy collector locks.
        time.sleep(POLL_WAIT_SECONDS)
        row = read_incident(findings, run_id)
    else:
        raise RuntimeError(
            "No completed attempt: check source progress, hourly budget, "
            "or active chat"
        )

    report = json.loads(row["finding"]) if row["finding"] else None

    return {
        "case": case["case"],
        "run_id": run_id,
        "status": row["status"],
        "attempts": row["attempts"],
        "last_error": row["last_error"],
        "checks": assess_finding(case["case"], report) if report else {},
        "evidence_count": len(report["evidence"]) if report else 0,
        "evidence_warnings": report.get("evidence_warnings", [])
        if report
        else [],
    }


def main() -> None:
    parser = argparse.ArgumentParser()

    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument(
        "--config", type=Path, default=Path("/etc/hermes-lab/executor.json")
    )
    parser.add_argument(
        "--plan",
        type=Path,
        default=Path("/etc/hermes-lab/collection.json"),
    )
    parser.add_argument(
        "--log-rules",
        type=Path,
        default=Path("/etc/hermes-lab/log-rules.json"),
    )
    parser.add_argument(
        "--state",
        type=Path,
        default=monitor_state.DIRECTORY,
    )
    parser.add_argument(
        "--collector-python", type=Path, default=COLLECTOR_PYTHON
    )
    parser.add_argument(
        "--findings", type=Path, default=Path("/srv/hermes-lab/findings")
    )
    parser.add_argument(
        "--code", type=Path, default=Path("/srv/hermes-lab/code")
    )

    args = parser.parse_args()

    manifest = json.loads(args.manifest.read_text())
    results = []
    output = args.manifest.with_name("results.json")

    for case in manifest["cases"]:
        result = run_case(
            case,
            config=args.config,
            collection_plan=args.plan,
            log_rules=args.log_rules,
            state=args.state,
            findings=args.findings,
            code=args.code,
            collector_python=args.collector_python,
        )
        results.append(result)
        output.write_text(json.dumps({"cases": results}, indent=2) + "\n")
        output.chmod(0o600)
        write_json(result)

    if any(
        row["status"] != "complete" or not all(row["checks"].values())
        for row in results
    ):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
