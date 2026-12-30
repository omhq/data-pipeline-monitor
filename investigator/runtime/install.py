import grp
import json
import logging
import os
import pwd
import shutil
import sqlite3
import subprocess
import time
from contextlib import closing, nullcontext
from pathlib import Path
from typing import Any

from incidents.database import UnsupportedLedger, validate_schema
from legacy_monitor.state import DIRECTORY
from observations.console import configure_logging
from observations.files import install_bytes
from tool_boundary.catalog import ToolPackages

from . import monitor_state
from .containers import validate_image, verify_image_python
from .locking import LOCK_PATH, investigation_lock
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
    selects_hermes,
)
from .sessions import SessionUnavailable

ROOT = Path("/srv/hermes-lab")
RELEASE = Path(__file__).resolve().parents[2]
OPS = ROOT / "ops"
UNITS = Path("/etc/systemd/system")
MONITOR_UNITS = (
    MONITOR_TARGET,
    *MONITOR_TIMERS,
    *MONITOR_JOBS,
    "hermes-lab-health.timer",
    "hermes-lab-health.service",
)
AGENT_UNITS = (
    AGENT_TARGET,
    *AGENT_TIMERS,
    *AGENT_JOBS,
    *AGENT_SERVICES,
    "hermes-lab-network-policy.service",
)
LOGGER = logging.getLogger(__name__)


def run(*args: str | Path, **kwargs: Any) -> subprocess.CompletedProcess[Any]:
    return subprocess.run(list(args), check=True, **kwargs)


def directory(path: Path, uid: int = 0, mode: int = 0o700) -> None:
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, mode)
    os.chown(path, uid, uid)


def key(path: Path) -> None:
    if not path.exists():
        run("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(path))


def prepare_monitor_state() -> None:
    """Give collection and checks a store only this group can read."""
    try:
        group = grp.getgrnam("hermes-lab-executor").gr_gid
    except KeyError:
        run("groupadd", "--system", "hermes-lab-executor")
        group = grp.getgrnam("hermes-lab-executor").gr_gid

    DIRECTORY.mkdir(parents=True, exist_ok=True, mode=0o750)
    os.chown(DIRECTORY, pwd.getpwnam("ec2-user").pw_uid, group)
    DIRECTORY.chmod(0o750)


def prepare_agent_directories() -> None:
    for folder in ("tool-home", "tool-workspace", "hermes", "workspace"):
        directory(ROOT / folder, 10000)

    directory(ROOT / "evidence", 1000, 0o755)
    directory(ROOT / "findings", 1000)
    directory(OPS / "tool-client", 10000)
    directory(OPS / "tool-server", 0, 0o755)

    key(OPS / "tool-client/id_ed25519")

    for path in (OPS / "tool-client").iterdir():
        os.chown(path, 10000, 10000)

    key(OPS / "tool-server/ssh_host_ed25519_key")

    public = (OPS / "tool-client/id_ed25519.pub").read_text()
    (OPS / "tool-server/authorized_keys").write_text(public)
    (OPS / "tool-server/authorized_keys").chmod(0o644)

    shutil.copy2(
        RELEASE / "investigator/runtime/sshd_config",
        OPS / "tool-server/sshd_config",
    )

    host = (OPS / "tool-server/ssh_host_ed25519_key.pub").read_text().split()

    (OPS / "known_hosts").write_text(
        "[hermes-lab-tools]:2222 " + " ".join(host[:2]) + "\n"
    )
    (OPS / "known_hosts").chmod(0o644)


def build_tools_image() -> tuple[str, str]:
    image = (RELEASE / "investigator/runtime/image.txt").read_text().strip()
    tools_tag = "hermes-lab-tools:" + RELEASE.name

    validate_image(image)
    run("docker", "pull", image, timeout=900)
    verify_image_python(image)
    run(
        "docker",
        "build",
        "--build-arg",
        "HERMES_IMAGE=" + image,
        "-f",
        str(RELEASE / "investigator/runtime/Tools.Dockerfile"),
        "-t",
        tools_tag,
        str(RELEASE / "investigator/runtime"),
    )

    tools_id = subprocess.check_output(
        ["docker", "image", "inspect", tools_tag, "--format", "{{.Id}}"],
        text=True,
    ).strip()

    return image, tools_id


def prepare_networks() -> None:
    if subprocess.run(
        ["docker", "network", "inspect", "hermes-lab-tools-net"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    ).returncode:
        run(
            "docker", "network", "create", "--internal", "hermes-lab-tools-net"
        )

    if subprocess.run(
        ["docker", "network", "inspect", "hermes-lab-runtime-net"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    ).returncode:
        run(
            "docker",
            "network",
            "create",
            "--opt",
            "com.docker.network.bridge.name=br-hl-runtime",
            "hermes-lab-runtime-net",
        )


def stop_services() -> None:
    # Stop through Hermes while its container is still alive, so its supported
    # lifecycle command persists stopped intent for the next s6 reconciliation.
    if (UNITS / "hermes-lab-runtime.service").exists():
        subprocess.run(
            [
                "docker",
                "exec",
                "--user",
                "hermes",
                "hermes-lab-runtime",
                "hermes",
                "gateway",
                "stop",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=30,
        )

    # Every entry point changes with the code symlink, including health checks.
    # install_units resumes them after code and units agree again.
    installed = [
        name
        for name in (*AGENT_UNITS, *MONITOR_UNITS)
        if (UNITS / name).exists()
    ]

    if installed:
        run("systemctl", "stop", *installed)


def save_checkpoint(first: bool) -> tuple[dict[str, Any] | None, Path]:
    old_runtime = (
        json.loads((OPS / "investigator.runtime.json").read_text())
        if not first
        else None
    )
    offline = ROOT / "checkpoints" / str(int(time.time()))

    directory(offline)

    for folder in ("hermes", "findings"):
        if (ROOT / folder).exists():
            shutil.copytree(ROOT / folder, offline / folder, symlinks=True)

    monitor_state.snapshot(ROOT, offline)

    return old_runtime, offline


def activate_release(
    old_runtime: dict[str, Any] | None,
    offline: Path,
    images: dict[str, str],
) -> None:
    current = ROOT / "code"

    if current.exists() and not current.is_symlink():
        current.rename(
            ROOT / ("code-before-operations-" + str(int(time.time())))
        )

    previous_release = str(current.resolve()) if current.is_symlink() else None
    staged = ROOT / ".code-next"

    staged.unlink(missing_ok=True)
    staged.symlink_to(RELEASE, target_is_directory=True)
    staged.replace(current)

    if old_runtime:
        (OPS / "rollback.json").write_text(
            json.dumps(
                {
                    "runtime": old_runtime,
                    "release": previous_release,
                    "checkpoint": str(offline),
                }
            )
        )

    (OPS / "investigator.runtime.json").write_text(
        json.dumps({**images, "release": str(RELEASE)})
    )
    install_bytes(RUNTIME_CONFIG, (ROOT / "investigator.json").read_bytes())


def install_agent() -> None:
    """Install the optional Hermes configuration, chat guide, and executor."""
    shutil.copy2(
        RELEASE / "investigator/runtime/config.yaml",
        ROOT / "hermes/config.yaml",
    )
    os.chown(ROOT / "hermes/config.yaml", 10000, 10000)
    (ROOT / "hermes/config.yaml").chmod(0o600)

    instructions = (RELEASE / "investigator/runbooks/CHAT.md").read_text()
    packages = ToolPackages.from_executor_config(
        json.loads((ROOT / "investigator.json").read_text())
    )

    manifest = OPS / "tool-packages.json"
    manifest.write_text(json.dumps(packages.manifest()))
    manifest.chmod(0o644)

    if "hermes-pipeline-health" in packages.enabled:
        instructions += (
            "\n"
            + (
                RELEASE / "investigator/capabilities/pipeline_health/skills/"
                "investigate_pipeline_health/SKILL.md"
            ).read_text()
        )

    (OPS / "chat-runbook.md").write_text(instructions)
    (OPS / "chat-runbook.md").chmod(0o644)

    run(
        "/usr/bin/python3.14",
        "-m",
        "investigator.runtime.install_executor",
        "--source",
        str(RELEASE),
        "--config",
        str(ROOT / "investigator.json"),
        "--release-id",
        RELEASE.name,
        cwd=RELEASE,
    )


def remove_agent_units() -> None:
    """Leave saved Hermes state in place, but nothing that can start it."""
    installed = [name for name in AGENT_UNITS if (UNITS / name).exists()]

    if installed:
        run("systemctl", "disable", *installed)

    for name in installed:
        (UNITS / name).unlink()


def install_units(was_running: bool, *, hermes: bool) -> None:
    if not hermes:
        remove_agent_units()

    for name in (*MONITOR_UNITS, *(AGENT_UNITS if hermes else ())):
        shutil.copy2(RELEASE / "investigator/runtime" / name, UNITS / name)

    Path("/usr/local/bin/labctl").write_text(
        "#!/bin/sh\n"
        "cd /srv/hermes-lab/code || exit 1\n"
        'exec /usr/bin/python3.14 -m investigator.runtime.control "$@"\n'
    )
    Path("/usr/local/bin/labctl").chmod(0o755)

    run("systemctl", "daemon-reload")
    run("systemctl", "enable", "--now", "hermes-lab-health.timer")

    if was_running:
        (OPS / "enabled").touch(mode=0o600)
        run("systemctl", "enable", "--now", MONITOR_TARGET)

        if hermes:
            run("systemctl", "enable", "--now", AGENT_TARGET)


def prepare_collector() -> None:
    """Prepare the collector's host dependency and operator configuration."""
    environment = ROOT / "collector-venv-py314"

    if not (environment / "bin/python").exists():
        run("/usr/bin/python3.14", "-m", "venv", str(environment))

    run(
        str(environment / "bin/python"),
        "-m",
        "pip",
        "install",
        "--requirement",
        str(RELEASE / "collector/requirements.txt"),
    )

    run(
        str(environment / "bin/python"),
        "-m",
        "legacy_monitor.configure",
        "--approved",
        str(ROOT / "investigator.json"),
        "--root",
        str(ROOT),
        "--destination",
        "/etc/hermes-lab",
        cwd=RELEASE,
    )


def activate() -> None:
    if os.geteuid() != 0:
        raise SystemExit("Run installer with sudo")

    database = ROOT / "findings/incidents.sqlite3"

    if database.exists():
        with closing(
            sqlite3.connect(f"file:{database}?mode=ro", uri=True)
        ) as ledger:
            validate_schema(ledger)

    notifications = ROOT / "findings" / DATABASE_NAME

    if notifications.exists():
        with closing(
            sqlite3.connect(f"file:{notifications}?mode=ro", uri=True)
        ) as delivery_state:
            validate_notifications(delivery_state)

    first = not (OPS / "investigator.runtime.json").exists()
    was_running = (OPS / "enabled").exists()

    if first and not was_running:
        poller_status = subprocess.run(
            ["systemctl", "is-active", "--quiet", "hermes-lab-poller.timer"]
        ).returncode
        was_running = poller_status == 0

    hermes = selects_hermes(
        json.loads((ROOT / "investigator.json").read_text())
    )

    directory(OPS)
    prepare_monitor_state()
    prepare_collector()

    # Complete builds before stopping the currently running deployment.
    images = {}

    if hermes:
        prepare_agent_directories()
        image, tools_id = build_tools_image()
        images = {"hermes_image": image, "tools_image": tools_id}
        prepare_networks()

    stop_services()

    old_runtime, offline = save_checkpoint(first)

    activate_release(old_runtime, offline, images)

    if hermes:
        install_agent()

    install_units(was_running, hermes=hermes)

    LOGGER.info(
        "Release activated with Hermes %s; saved state preserved. "
        "Use sudo labctl status.",
        "enabled" if hermes else "disabled",
    )


def main() -> None:
    configure_logging()

    if os.geteuid() != 0:
        raise SystemExit("Run installer with sudo")

    # Without saved findings there is no investigation to interrupt.
    guard = (
        investigation_lock()
        if LOCK_PATH.parent.exists()
        else nullcontext(True)
    )

    with guard as acquired:
        if not acquired:
            raise SessionUnavailable(
                "Finish the active investigation before deploying"
            )

        try:
            activate()
        except UnsupportedLedger as error:
            raise SystemExit(
                str(error) + ". Activation stopped; running services were "
                "preserved. See docs/RECOVERY.md for recovery options."
            ) from None


if __name__ == "__main__":
    main()
