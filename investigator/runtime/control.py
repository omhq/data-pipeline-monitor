import argparse
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path
from typing import Any

from incidents.queue import budget_status
from monitor import pool, state
from monitor.configurations import CONFIGURATIONS
from observations.console import configure_logging, write_json

from . import monitor_state
from .containers import verify_image_python
from .notification_store import DATABASE_NAME
from .notification_store import (
    validate_schema as validate_notifications,
)
from .services import (
    AGENT_JOBS,
    AGENT_SERVICES,
    AGENT_TARGET,
    AGENT_TIMERS,
    MONITOR_JOBS,
    MONITOR_TARGET,
    MONITOR_TIMERS,
    RUNTIME_CONFIG,
    hermes_enabled,
)

ROOT = Path("/srv/hermes-lab")
OPS = ROOT / "ops"
AGENT_ACTIONS = ("chat", "login", "upgrade", "rollback")

LOGGER = logging.getLogger(__name__)


def run(
    *args: str | Path, check: bool = True, **kwargs: Any
) -> subprocess.CompletedProcess[Any]:
    return subprocess.run(list(args), check=check, **kwargs)


def agent_units() -> tuple[str, ...]:
    """List Hermes units only where the optional agent is installed."""
    if not hermes_enabled():
        return ()

    return (*AGENT_TIMERS, *AGENT_JOBS, *AGENT_SERVICES, AGENT_TARGET)


def pause() -> None:
    (OPS / "enabled").unlink(missing_ok=True)
    agent = agent_units()
    targets = (MONITOR_TARGET, AGENT_TARGET) if agent else (MONITOR_TARGET,)
    run("systemctl", "disable", *targets)

    # Wait for each child; stopping only the target may return first.
    run(
        "systemctl",
        "stop",
        *MONITOR_TIMERS,
        *MONITOR_JOBS,
        MONITOR_TARGET,
        *agent,
    )


def configure_collector(observations: Path | None = None) -> None:
    """Install a runtime-supplied YAML with the collector's isolated parser."""
    arguments = [
        str(ROOT / "collector-venv-py314/bin/python"),
        "-m",
        "monitor.configure",
        "--approved",
        str(RUNTIME_CONFIG),
        "--root",
        str(ROOT),
        "--destination",
        "/etc/hermes-lab",
    ]

    if observations is not None:
        arguments.extend(["--catalog", str(observations)])

    run(*arguments, cwd=ROOT / "code")


def start(observations: Path | None = None) -> None:
    configure_collector(observations)
    start_services()


def start_services() -> None:
    (OPS / "enabled").touch(mode=0o600)
    run("systemctl", "enable", MONITOR_TARGET)
    run("systemctl", "start", MONITOR_TARGET, *MONITOR_TIMERS)

    # Monitoring is already running if the optional agent fails to start.
    if hermes_enabled():
        run("systemctl", "enable", AGENT_TARGET)
        run(
            "systemctl",
            "start",
            AGENT_TARGET,
            *AGENT_SERVICES,
            *AGENT_TIMERS,
        )


def recent_events() -> dict[str, int] | None:
    """Count the last day of events, or return None before the first one."""
    path = state.DIRECTORY / pool.FILENAME

    if not path.exists():
        return None

    with closing(pool.connect(path, readonly=True)) as events:
        return pool.counts(events, int(time.time()) - 86400)


def agent_status() -> dict[str, Any]:
    if not hermes_enabled():
        return {"enabled": False}

    budget = None
    database = ROOT / "findings/incidents.sqlite3"

    if database.exists():
        with closing(
            sqlite3.connect(f"file:{database}?mode=ro", uri=True)
        ) as ledger:
            budget = budget_status(ledger, int(time.time()))

    return {
        "enabled": True,
        "runtime": json.loads((OPS / "investigator.runtime.json").read_text()),
        "investigation_budget": budget,
    }


def status() -> None:
    write_json(
        {
            "mode": "running" if (OPS / "enabled").exists() else "paused",
            "configuration": {
                entry.identifier: str(ROOT / entry.yaml_filename)
                for entry in CONFIGURATIONS.entries
            },
            "monitor_state": str(state.DIRECTORY),
            "events_last_24h": recent_events(),
            "hermes": agent_status(),
        },
        indent=2,
    )

    agent = agent_units()
    run(
        "systemctl",
        "--no-pager",
        "show",
        MONITOR_TARGET,
        *MONITOR_TIMERS,
        "hermes-lab-health.timer",
        *agent,
        "-p",
        "Id",
        "-p",
        "ActiveState",
        check=False,
    )

    if agent:
        run(
            "docker",
            "ps",
            "--filter",
            "name=hermes-lab-",
            "--format",
            "{{.Names}} {{.Status}}",
            check=False,
        )

    if (OPS / "health.json").exists():
        write_json(json.loads((OPS / "health.json").read_text()))


def checkpoint() -> Path:
    """Save an offline checkpoint; off-host backups are still required."""
    target = ROOT / "checkpoints" / str(time.time_ns())
    target.mkdir(parents=True, mode=0o700)

    for folder in ("hermes", "findings"):
        if (ROOT / folder).exists():
            shutil.copytree(ROOT / folder, target / folder, symlinks=True)

    shutil.copy2(
        OPS / "investigator.runtime.json", target / "investigator.runtime.json"
    )

    monitor_state.snapshot(ROOT, target)

    (OPS / "checkpoint.json").write_text(json.dumps({"path": str(target)}))

    return target


def validate_agent_state(stage: Path) -> None:
    for relative in ("hermes/state.db", "findings/incidents.sqlite3"):
        path = stage / relative

        if not path.is_file():
            raise SystemExit("Restore is missing a core SQLite database")

        with closing(sqlite3.connect(path)) as database:
            if (
                database.execute("PRAGMA integrity_check").fetchone()[0]
                != "ok"
            ):
                raise SystemExit("Restored SQLite integrity check failed")

    notifications = stage / "findings" / DATABASE_NAME

    if notifications.exists():
        with closing(sqlite3.connect(notifications)) as delivery_state:
            validate_notifications(delivery_state)

            if (
                delivery_state.execute("PRAGMA integrity_check").fetchone()[0]
                != "ok"
            ):
                raise SystemExit(
                    "Restored notification integrity check failed"
                )


def require_stopped() -> None:
    if (OPS / "enabled").exists():
        raise SystemExit("Pause the runtime before restoring files")

    agent = (*AGENT_JOBS, *AGENT_SERVICES) if hermes_enabled() else ()

    for service in (*MONITOR_JOBS, *agent):
        result = subprocess.run(["systemctl", "is-active", "--quiet", service])

        if result.returncode == 0:
            raise SystemExit(
                "Runtime services must be stopped before restoring files"
            )


def restore_files(source: str | Path) -> None:
    require_stopped()
    source = Path(source).resolve()

    if source == ROOT or (
        ROOT in source.parents and ROOT / "checkpoints" not in source.parents
    ):
        raise SystemExit(
            "Restore source must be an independently mounted recovery volume"
        )

    owners = {"hermes": 10000, "findings": 1000} if hermes_enabled() else {}

    for folder in owners:
        if not (source / folder).is_dir():
            raise SystemExit(
                "Restore source must contain hermes/ and findings/"
            )

    if not any(
        (source / filename).is_file()
        for filename in CONFIGURATIONS.yaml_filenames
    ):
        raise SystemExit("Restore source has no monitoring configuration")

    stage = ROOT / (".restore-" + str(time.time_ns()))
    stage.mkdir(mode=0o700)

    try:
        for folder in owners:
            shutil.copytree(source / folder, stage / folder, symlinks=True)

        if owners:
            validate_agent_state(stage)

        monitor_state.validate(source)
        saved = checkpoint()

        monitor_state.restore(ROOT, source)

        for folder, uid in owners.items():
            for path in [stage / folder, *(stage / folder).rglob("*")]:
                os.chown(path, uid, uid, follow_symlinks=False)

            (ROOT / folder).rename(saved / ("live-" + folder))
            (stage / folder).rename(ROOT / folder)

        if owners:
            # Current reviewed runtime configuration stays authoritative.
            shutil.copy2(
                ROOT / "code/investigator/runtime/config.yaml",
                ROOT / "hermes/config.yaml",
            )
            os.chown(ROOT / "hermes/config.yaml", 10000, 10000)

        LOGGER.info(
            "Files restored and checked. Start the runtime. If Hermes is "
            "enabled, reauthenticate if its saved OAuth token has expired."
        )
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def replace_runtime(state: dict[str, str]) -> None:
    state = {**state, "release": str((ROOT / "code").resolve())}
    (OPS / "investigator.runtime.json").write_text(json.dumps(state))


def change_image(action: str, image: str | None = None) -> None:
    """Checkpoint offline and preserve running intent during image changes."""
    was_running = (OPS / "enabled").exists()
    previous = json.loads((OPS / "investigator.runtime.json").read_text())
    selected_runtime: dict[str, str] = previous

    if action == "upgrade":
        if not image or not re.fullmatch(
            r"nousresearch/hermes-agent@sha256:[a-f0-9]{64}", image
        ):
            raise SystemExit("Supply --image with a reviewed official digest")

        run("docker", "pull", image, timeout=900)
        verify_image_python(image)

        selected_runtime = {**previous, "hermes_image": image}
    elif action == "rollback" and not (OPS / "rollback.json").exists():
        raise SystemExit(
            "No previous deployment has been recorded for rollback"
        )

    if action == "rollback":
        rollback = json.loads((OPS / "rollback.json").read_text())
        selected_runtime = rollback["runtime"]
        verify_image_python(selected_runtime["hermes_image"])

    pause()

    saved = checkpoint()

    if action == "upgrade":
        (OPS / "rollback.json").write_text(
            json.dumps({"runtime": previous, "checkpoint": str(saved)})
        )
    if action in ("upgrade", "rollback"):
        # Apply the validated image selection without replaying OAuth state.
        replace_runtime(selected_runtime)

    if was_running:
        try:
            start()
        except subprocess.CalledProcessError:
            pause()
            replace_runtime(previous)
            start()

            raise SystemExit(
                "Requested runtime failed readiness; "
                "the previous image selection was restored"
            )

    LOGGER.info("Offline checkpoint saved; state files were preserved.")


def require_hermes(action: str) -> None:
    if not hermes_enabled():
        raise SystemExit(
            f"labctl {action} needs Hermes, which is disabled. Set "
            "hermes_enabled to true and install the runtime again."
        )


def main() -> None:
    configure_logging()

    # These commands own their options, so hand them over before parsing.
    if sys.argv[1:2] in (["chat"], ["events"]):
        action = sys.argv[1]

        if os.geteuid() != 0:
            raise SystemExit("Use sudo labctl " + action)
        if action == "chat":
            require_hermes(action)

        module = (
            "investigator.runtime.chat"
            if action == "chat"
            else "monitor.events"
        )
        raise SystemExit(
            subprocess.call(
                ["/usr/bin/python3.14", "-m", module, *sys.argv[2:]],
                cwd=ROOT / "code",
            )
        )

    parser = argparse.ArgumentParser()

    parser.add_argument(
        "action",
        choices=[
            "start",
            "pause",
            "stop",
            "status",
            "restart",
            "reset-collector",
            "upgrade",
            "rollback",
            "checkpoint",
            "restore-files",
            "login",
            "chat",
            "events",
        ],
    )
    parser.add_argument(
        "--image", help="Reviewed official Hermes digest for upgrade"
    )
    parser.add_argument(
        "--source", help="Mounted backup's srv/hermes-lab directory"
    )
    parser.add_argument(
        "--observations",
        type=Path,
        help="YAML for start, restart, or reset-collector",
    )
    parser.add_argument(
        "--since",
        help="Reset collection to now or a lookback such as 15m (up to 24h)",
    )
    args = parser.parse_args()

    if args.observations is not None and args.action not in (
        "start",
        "restart",
        "reset-collector",
    ):
        parser.error(
            "--observations requires start, restart, or reset-collector"
        )
    if args.since is not None and args.action != "reset-collector":
        parser.error("--since is supported only for reset-collector")

    if os.geteuid() != 0:
        raise SystemExit("Run with sudo: sudo labctl " + args.action)

    OPS.mkdir(exist_ok=True, mode=0o700)

    if args.action in AGENT_ACTIONS:
        require_hermes(args.action)

    if args.action in ("pause", "stop"):
        pause()
    elif args.action == "start":
        start(args.observations)
    elif args.action == "status":
        status()
    elif args.action == "restart":
        # Reject an invalid replacement before interrupting the live runtime.
        configure_collector(args.observations)
        pause()
        start_services()
    elif args.action == "reset-collector":
        arguments = [
            str(ROOT / "collector-venv-py314/bin/python"),
            "-m",
            "investigator.runtime.reset_collector",
            "--since",
            args.since if args.since is not None else "now",
        ]

        if args.observations is not None:
            arguments.extend(["--observations", str(args.observations)])

        result = run(*arguments, cwd=ROOT / "code", check=False)

        if result.returncode:
            raise SystemExit("Collector reset failed; see diagnostic above.")
    elif args.action == "restore-files":
        if not args.source:
            parser.error("restore-files requires --source")

        restore_files(args.source)
    elif args.action == "login":
        run(
            "docker",
            "exec",
            "-it",
            "--user",
            "hermes",
            "hermes-lab-runtime",
            "hermes",
            "auth",
            "add",
            "openai-codex",
            "--no-browser",
        )
    elif args.action in ("checkpoint", "upgrade", "rollback"):
        change_image(args.action, args.image)


if __name__ == "__main__":
    main()
