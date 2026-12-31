import argparse
import grp
import json
import logging
import os
import pwd
import re
import shutil
import subprocess
from pathlib import Path

from legacy_monitor.pipeline_health.collection import with_collection
from legacy_monitor.pipeline_health.definition import bind, parse
from observations.console import configure_logging

from .services import CONFIGURATION, selects_hermes

ROOT = Path("/opt/hermes-lab-executor")
UNIT = "hermes-lab-executor.service"
LOGGER = logging.getLogger(__name__)


def run(*command: str) -> None:
    subprocess.run(command, check=True)


def main() -> None:
    configure_logging()

    parser = argparse.ArgumentParser()

    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--release-id", required=True)

    args = parser.parse_args()

    if os.geteuid() != 0 or not re.fullmatch(r"[a-f0-9]{20}", args.release_id):
        raise SystemExit("Root and a valid release identifier are required")

    config = json.loads(args.config.read_text())

    if not selects_hermes(config):
        raise SystemExit("Hermes is disabled in this runtime configuration")

    definition = json.loads(
        (CONFIGURATION / "pipeline-health.json").read_text()
    )
    parsed = parse(definition)
    collection = json.loads((CONFIGURATION / "collection.json").read_text())
    bind(parsed, with_collection(config, parsed, collection))

    try:
        grp.getgrgid(10000)
    except KeyError:
        run("groupadd", "--gid", "10000", "hermes-lab-agent")

    try:
        pwd.getpwnam("hermes-lab-executor")
    except KeyError:
        run(
            "useradd",
            "--system",
            "--gid",
            "hermes-lab-executor",
            "--no-create-home",
            "--shell",
            "/sbin/nologin",
            "hermes-lab-executor",
        )

    release = ROOT / "releases" / args.release_id

    release.parent.mkdir(parents=True, exist_ok=True)

    if not release.exists():
        for package in (
            "aws_access",
            "legacy_monitor",
            "observations",
            "tool_boundary",
            "investigator/capabilities",
        ):
            shutil.copytree(
                args.source / package,
                release / package,
                ignore=shutil.ignore_patterns("__pycache__"),
            )

        for relative in (
            "investigator/__init__.py",
            "investigator/runtime/__init__.py",
            "investigator/runtime/verify_executor.py",
        ):
            destination = release / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(args.source / relative, destination)

    for path in (ROOT, ROOT / "releases", release, *release.rglob("*")):
        os.chown(path, 0, 0)
        path.chmod(0o755 if path.is_dir() else 0o644)

    config_path = CONFIGURATION / "executor.json"

    config_path.write_text(json.dumps(config))
    config_path.chmod(0o644)

    shutil.copy2(
        args.source / "investigator/runtime" / UNIT,
        Path("/etc/systemd/system") / UNIT,
    )

    staged = ROOT / ".code-next"

    staged.unlink(missing_ok=True)
    staged.symlink_to(release, target_is_directory=True)
    staged.replace(ROOT / "code")

    run("systemctl", "daemon-reload")
    # Drop links that an earlier release made from another target.
    run("systemctl", "reenable", UNIT)

    if Path("/srv/hermes-lab/ops/enabled").exists():
        run("systemctl", "restart", UNIT)

    LOGGER.info("Executor installed; Hermes runtime and findings preserved.")


if __name__ == "__main__":
    main()
