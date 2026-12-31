import json
import logging
import os
import shutil
import signal
import sqlite3
import time
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import Any

from collector.execution import Deadline
from engine.store import StoreError
from nodes.workbench import Workbench
from observations.configuration import InvalidConfiguration
from observations.files import install_bytes

from . import alerts
from .access import SEND_SECONDS, Access, load_access
from .definitions import Definitions, Version
from .watch import Watch

STATUS_FILENAME = "status.json"
CYCLE_SECONDS = 15
HEARTBEAT_SECONDS = 60
STALE_SECONDS = 600
MINIMUM_FREE_BYTES = 1024**3
METRIC_NAMESPACE = "DataPipelineMonitor"
LOGGER = logging.getLogger(__name__)


class Service:
    """Follow whatever is live, and tell you about it.

    A step that fails is reported and skips only itself.
    """

    def __init__(
        self, access: Access, definitions: Definitions, directory: Path
    ) -> None:
        self.access = access
        self.definitions = definitions
        self.directory = directory
        self.watches: dict[str, Watch] = {}
        # Versions that could not start, so the reason is logged only once.
        self.refused: dict[str, Version] = {}
        self.issues: list[str] = []
        self.reported = ["starting"]
        self.next_heartbeat = 0.0

    def close(self) -> None:
        for watch in self.watches.values():
            watch.close()

    @property
    def behind(self) -> bool:
        return any(watch.runner.behind for watch in self.watches.values())

    def attempt(self, what: str, step: Callable[[], object]) -> None:
        try:
            step()
        except Exception as error:
            self.issues.append(f"{what}_failed")
            LOGGER.warning(
                "Step failed. step=%s error_type=%s code=%s",
                what,
                type(error).__name__,
                getattr(error, "code", None),
            )

    def refresh(self) -> None:
        """Start, replace, and stop watches to match what is live."""
        live = self.definitions.live()

        for name, watch in list(self.watches.items()):
            if live.get(name) != watch.version:
                watch.close()
                del self.watches[name]

                if name not in live:
                    LOGGER.info("Stopped %s.", name)

        for name, version in live.items():
            if name in self.watches:
                continue

            try:
                self.watches[name] = Watch(
                    version,
                    self.access.connections,
                    self.directory,
                    self.save_status,
                )
            except (InvalidConfiguration, StoreError, sqlite3.Error) as error:
                # It was valid when published, so the access has changed.
                self.issues.append(f"definition_refused: {name}")

                if self.refused.get(name) != version:
                    LOGGER.warning("Can't start %s: %s", name, error)

                self.refused[name] = version
            else:
                self.refused.pop(name, None)
                LOGGER.info("Following %s, version %d.", name, version.number)

    def watch(self) -> None:
        for name, watch in self.watches.items():
            self.attempt(
                f"checks_of_{name}",
                lambda: watch.tick(int(time.time() * 1000)),
            )
            self.issues += watch.issues(int(time.time() * 1000))

    def alert(self) -> None:
        topic = self.access.topic

        if topic is None:
            return

        def send() -> None:
            stores = {
                name: watch.store for name, watch in self.watches.items()
            }

            if alerts.send(
                stores, self.directory, topic.publish, int(time.time())
            ):
                LOGGER.info("Alert sent.")

        self.attempt("alerts", send)

    def beat(self) -> None:
        """Tell AWS we are alive. Its alarm emails you when this stops."""
        heartbeat = self.access.heartbeat

        if heartbeat is None or time.monotonic() < self.next_heartbeat:
            return

        metric = {
            "MetricName": "Healthy",
            "Dimensions": [{"Name": "Monitor", "Value": heartbeat.name}],
            "Value": int(not self.issues),
            "Unit": "Count",
        }
        self.next_heartbeat = time.monotonic() + HEARTBEAT_SECONDS
        self.attempt(
            "heartbeat",
            lambda: heartbeat.connection.call(
                "cloudwatch",
                "put-metric-data",
                [
                    f"--namespace={METRIC_NAMESPACE}",
                    f"--metric-data={json.dumps([metric])}",
                ],
                Deadline(SEND_SECONDS),
            ),
        )

    def save_status(self) -> None:
        """Also called between long reads, to show that the loop turns."""
        now_ms = int(time.time() * 1000)
        status = {
            "healthy": not self.reported,
            "issues": self.reported,
            "definitions": {
                name: watch.describe(now_ms)
                for name, watch in self.watches.items()
            },
            "alive_at": now_ms // 1000,
        }
        install_bytes(
            self.directory / STATUS_FILENAME, json.dumps(status).encode()
        )

    def cycle(self) -> list[str]:
        """Do everything once and return what is wrong with the monitor."""
        self.issues = []
        self.attempt("definitions", self.refresh)
        self.watch()
        self.alert()

        if shutil.disk_usage(self.directory).free < MINIMUM_FREE_BYTES:
            self.issues.append("low_disk")

        self.beat()
        self.reported = self.issues
        self.save_status()
        return self.issues


def run(configuration: Path, directory: Path) -> None:
    os.umask(0o027)
    access = load_access(configuration)
    # Docker stops a container with SIGTERM. Saved state is transactional.
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    previous: list[str] | None = None

    with (
        closing(
            Definitions(directory, Workbench(access.connections))
        ) as definitions,
        closing(Service(access, definitions, directory)) as service,
    ):
        LOGGER.info("Monitoring started.")

        try:
            while True:
                started = time.monotonic()
                issues = service.cycle()

                if issues != previous:
                    LOGGER.log(
                        logging.WARNING if issues else logging.INFO,
                        "Monitor is %s.",
                        "unhealthy: " + "; ".join(issues)
                        if issues
                        else "healthy",
                    )

                previous = issues

                if not service.behind:
                    spent = time.monotonic() - started
                    time.sleep(max(0, CYCLE_SECONDS - spent))
        except KeyboardInterrupt:
            LOGGER.info("Monitoring stopped.")


def read_status(directory: Path) -> dict[str, Any]:
    path = directory / STATUS_FILENAME

    if not path.exists():
        return {"healthy": False, "issues": ["starting"], "alive_at": 0}

    status = json.loads(path.read_text())

    if not is_recent(status):
        return {**status, "healthy": False, "issues": ["monitor_stopped"]}

    return status


def is_recent(status: dict[str, Any]) -> bool:
    return time.time() - status.get("alive_at", 0) <= STALE_SECONDS


def is_running(directory: Path) -> bool:
    """Say if the loop is turning, whatever it found."""
    return is_recent(read_status(directory))
