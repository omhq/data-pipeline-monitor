import json
import logging
import os
import shutil
import signal
import tempfile
import time
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from collector import poll
from collector.execution import CollectionError, Deadline
from collector.providers.aws.client import AwsClient
from collector.providers.aws.identity import AwsIdentity
from observations.configuration import InvalidConfiguration
from observations.files import install_bytes

from . import alerts, pool
from .access import ACCESS_FILENAME, load_access
from .configurations import (
    LOG_RULES_FILENAME,
    PIPELINE_HEALTH_FILENAME,
    YAML_FILENAME,
)
from .configure import TEMPLATES, configure
from .log_rules import cli as log_rules
from .pipeline_health import cli as pipeline_health

STATUS_FILENAME = "status.json"
CYCLE_SECONDS = 15
HEARTBEAT_SECONDS = 60
STALE_SECONDS = 600
AWS_SECONDS = 40
MINIMUM_FREE_BYTES = 1024**3
METRIC_NAMESPACE = "DataPipelineMonitor"
LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class Settings:
    """Both configuration files, checked and ready to run."""

    access: dict[str, Any]
    collection: dict[str, Any]
    log_rules: dict[str, Any]
    deliveries: dict[str, Any]


def load_settings(directory: Path) -> Settings:
    for filename in (ACCESS_FILENAME, YAML_FILENAME):
        if not (directory / filename).is_file():
            raise InvalidConfiguration(f"{filename} is missing")

    access = load_access(directory / ACCESS_FILENAME)

    with tempfile.TemporaryDirectory() as temporary:
        compiled = Path(temporary)

        try:
            collection = configure(directory, TEMPLATES, access, compiled)
        except CollectionError as error:
            raise InvalidConfiguration(
                f"{YAML_FILENAME} uses something {ACCESS_FILENAME} does not "
                f"allow ({error.code})"
            ) from None

        return Settings(
            access,
            collection,
            json.loads((compiled / LOG_RULES_FILENAME).read_text()),
            json.loads((compiled / PIPELINE_HEALTH_FILENAME).read_text()),
        )


def aws(access: dict[str, Any], *command: str) -> dict[str, Any]:
    service, operation, *arguments = command
    client = AwsClient(AwsIdentity.load(access))
    return client.call(service, operation, arguments, Deadline(AWS_SECONDS))


class Service:
    """Collect, check, and alert in turn. A failing step skips only itself."""

    def __init__(self, settings: Settings, directory: Path) -> None:
        self.settings = settings
        self.directory = directory
        self.issues: list[str] = []
        self.next_heartbeat = 0.0

    def attempt(
        self, name: str, step: Callable[[], dict[str, Any] | None]
    ) -> dict[str, Any]:
        try:
            result = step()
        except Exception as error:
            self.issues.append(f"{name}_failed")
            LOGGER.warning(
                "Step failed. step=%s error_type=%s code=%s",
                name,
                type(error).__name__,
                getattr(error, "code", None),
            )
            return {}

        return result or {}

    def collect(self) -> None:
        settings = self.settings
        result = self.attempt(
            "collection",
            lambda: poll.run(
                settings.access, settings.collection, self.directory
            ),
        )

        for source in result.get("sources", {}).values():
            if source["status"] == "failed":
                self.issues.append(
                    f"log_not_collected: {', '.join(source['aliases'])} "
                    f"({source['last_error']})"
                )

    def check(self) -> None:
        settings = self.settings
        rules = self.attempt(
            "log_rules",
            lambda: log_rules.run(
                settings.log_rules, settings.collection, self.directory
            ),
        )

        for log, state in rules.get("sources", {}).items():
            if state in ("failed", "retention_gap"):
                self.issues.append(f"log_rules_{state}: {log}")

        deliveries = self.attempt(
            "delivery_checks",
            lambda: pipeline_health.run(
                settings.access,
                settings.deliveries,
                settings.collection,
                self.directory,
            ),
        )

        if deliveries.get("check_errors"):
            self.issues.append("delivery_checks_failed")

    def publish(self, subject: str, message: str) -> None:
        access = self.settings.access
        aws(
            access,
            "sns",
            "publish",
            "--topic-arn",
            access["alert_topic_arn"],
            "--subject",
            subject,
            "--message",
            message,
        )
        LOGGER.info("Alert sent.")

    def alert(self) -> None:
        if self.settings.access.get("alert_topic_arn") is None:
            return

        self.attempt(
            "alerts",
            lambda: alerts.send(
                self.directory, self.publish, int(time.time())
            ),
        )

    def beat(self) -> None:
        """Tell AWS we are alive. Its alarm emails you when this stops."""
        access = self.settings.access
        name = access.get("heartbeat_name")

        if name is None or time.monotonic() < self.next_heartbeat:
            return

        healthy = int(not self.issues)
        self.next_heartbeat = time.monotonic() + HEARTBEAT_SECONDS
        self.attempt(
            "heartbeat",
            lambda: aws(
                access,
                "cloudwatch",
                "put-metric-data",
                "--namespace",
                METRIC_NAMESPACE,
                "--metric-data",
                json.dumps(
                    [
                        {
                            "MetricName": "Healthy",
                            "Dimensions": [{"Name": "Monitor", "Value": name}],
                            "Value": healthy,
                            "Unit": "Count",
                        }
                    ]
                ),
            ),
        )

    def cycle(self) -> dict[str, Any]:
        self.issues = []
        self.collect()
        self.check()
        self.alert()

        if shutil.disk_usage(self.directory).free < MINIMUM_FREE_BYTES:
            self.issues.append("low_disk")

        self.beat()
        status = {
            "healthy": not self.issues,
            "issues": self.issues,
            "completed_at": int(time.time()),
        }
        install_bytes(
            self.directory / STATUS_FILENAME, json.dumps(status).encode()
        )
        return status


def run(configuration: Path, directory: Path) -> None:
    os.umask(0o027)
    settings = load_settings(configuration)
    service = Service(settings, directory)
    # Docker stops a container with SIGTERM. Saved state is transactional.
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    previous: list[str] | None = None
    LOGGER.info("Monitoring started.")

    try:
        while True:
            started = time.monotonic()
            issues = service.cycle()["issues"]

            if issues != previous:
                LOGGER.log(
                    logging.WARNING if issues else logging.INFO,
                    "Monitor is %s.",
                    "unhealthy: " + "; ".join(issues) if issues else "healthy",
                )

            previous = issues
            time.sleep(max(0, CYCLE_SECONDS - (time.monotonic() - started)))
    except KeyboardInterrupt:
        LOGGER.info("Monitoring stopped.")


def read_status(directory: Path) -> dict[str, Any]:
    path = directory / STATUS_FILENAME

    if not path.exists():
        return {"healthy": False, "issues": ["starting"], "completed_at": 0}

    status = json.loads(path.read_text())

    if time.time() - status["completed_at"] > STALE_SECONDS:
        return {**status, "healthy": False, "issues": ["monitor_stopped"]}

    return status


def is_running(directory: Path) -> bool:
    """Say if the loop is turning, whatever it found on AWS."""
    status = read_status(directory)
    return time.time() - status["completed_at"] <= STALE_SECONDS


def describe_status(directory: Path) -> dict[str, Any]:
    path = directory / pool.FILENAME
    counts = None

    if path.exists():
        with closing(pool.connect(path, readonly=True)) as events:
            counts = pool.counts(events, int(time.time()) - 86400)

    return {**read_status(directory), "events_last_24h": counts}
