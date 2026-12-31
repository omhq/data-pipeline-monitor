import gzip
import io
import json
import tarfile
from pathlib import Path

import yaml

from legacy_monitor.pipeline_health.definition import approved_resources
from tool_boundary.catalog import ToolPackages
from tool_boundary.loader import load_tools

from .services import selects_hermes

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def validate_tool_configuration(executor_config: bytes) -> None:
    """Reject invalid resources, and stale packages when Hermes is enabled."""
    decoded = json.loads(executor_config)
    hermes = selects_hermes(decoded)

    try:
        approved_resources(decoded)
    except ValueError, TypeError:
        raise ValueError("Invalid pipeline resource configuration") from None

    if not hermes:
        return

    try:
        snapshot = ToolPackages.from_executor_config(decoded)
        load_tools(decoded)
        configuration = yaml.safe_load(
            (PROJECT_ROOT / "investigator/runtime/config.yaml").read_text()
        )
        selected = ToolPackages.from_agent_config(configuration)
    except ValueError, TypeError, yaml.YAMLError:
        raise ValueError("Invalid agent tool package configuration") from None

    if snapshot != selected:
        raise ValueError(
            "Agent YAML differs from approved tool configuration; "
            "update the resource configuration before deploying"
        )


def build_archive(root: Path = PROJECT_ROOT) -> bytes:
    """Package source folders, excluding local state and Python bytecode."""
    archive = io.BytesIO()
    paths = []

    for folder in (
        "aws_access",
        "collector",
        "observations",
        "incidents",
        "investigator",
        "legacy_monitor",
        "tool_boundary",
        "pipeline",
        "evals",
    ):
        paths.extend((root / folder).rglob("*"))

    with tarfile.open(fileobj=archive, mode="w") as bundle:
        for path in sorted(paths):
            relative = path.relative_to(root)

            if not path.is_file() or any(
                part.startswith(".") or part in {"__pycache__", "findings"}
                for part in relative.parts
            ):
                continue

            info = bundle.gettarinfo(str(path), arcname=str(relative))
            info.uid = info.gid = 0
            info.uname = info.gname = ""
            info.mtime = 0
            info.mode = 0o755 if info.mode & 0o111 else 0o644

            with path.open("rb") as source:
                bundle.addfile(info, source)

    return gzip.compress(archive.getvalue(), mtime=0)
