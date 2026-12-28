import json
from pathlib import Path

CONFIGURATION = Path("/etc/hermes-lab")
RUNTIME_CONFIG = CONFIGURATION / "runtime.json"

MONITOR_TARGET = "hermes-lab.target"
MONITOR_TIMERS = (
    "hermes-lab-poller.timer",
    "hermes-lab-log-rules.timer",
    "hermes-lab-pipeline-health.timer",
)
MONITOR_JOBS = tuple(
    timer.replace(".timer", ".service") for timer in MONITOR_TIMERS
)

AGENT_TARGET = "hermes-lab-agent.target"
AGENT_TIMERS = (
    "hermes-lab-investigation.timer",
    "hermes-lab-notifications.timer",
)
AGENT_JOBS = tuple(
    timer.replace(".timer", ".service") for timer in AGENT_TIMERS
)
AGENT_SERVICES = (
    "hermes-lab-runtime.service",
    "hermes-lab-tools.service",
    "hermes-lab-executor.service",
)


def selects_hermes(configuration: object) -> bool:
    """Hermes is optional; monitoring runs alone unless it is requested."""
    if type(configuration) is not dict:
        raise ValueError("Invalid runtime configuration")

    selected = configuration.get("hermes_enabled", False)

    if type(selected) is not bool:
        raise ValueError("hermes_enabled must be true or false")

    return selected


def hermes_enabled(path: Path = RUNTIME_CONFIG) -> bool:
    return path.exists() and selects_hermes(json.loads(path.read_bytes()))
