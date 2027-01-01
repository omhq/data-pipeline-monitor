import json
import sys
import time
from pathlib import Path
from typing import Any

DATA = Path("/data")
STATUS_FILENAME = "status.json"
STALE_SECONDS = 600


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


if __name__ == "__main__":
    # Docker asks this every few seconds, so it loads nothing else.
    sys.exit(0 if is_running(DATA) else 1)
