import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

import yaml

from legacy_monitor.definition import compile_definition
from legacy_monitor.pipeline_health.evidence import (
    EvidenceReader,
    EvidenceUnavailable,
)

ROOT = Path(__file__).resolve().parents[2]
CONFIG: dict[str, Any] = {
    "health_resources": {
        "pipeline_output": {
            "adapter": "s3_object",
            "bucket": "example-lab-bucket",
            "region": "us-east-1",
            "prefix": "output/",
        },
        "pipeline_input": {
            "adapter": "s3_object",
            "bucket": "example-lab-bucket",
            "region": "us-east-1",
            "prefix": "input/",
        },
    },
    "cloudtrail_resource_names": [],
    "account_id": "111111111111",
    "region": "us-east-1",
    "bucket": "example-lab-bucket",
    "log_group": "/aws/lambda/example-loader",
}


def documented_definitions() -> list[dict[str, Any]]:
    """Compile the guide's examples with context for tests that read it."""
    guide = (ROOT / "docs/OBSERVATION_CONFIG.md").read_text()
    definitions = [
        compile_definition(yaml.safe_load(block)).pipeline_health
        for block in re.findall(r"```yaml\n(version:.*?)\n```", guide, re.S)
    ]

    for definition in definitions:
        for identifier, pipeline in definition["pipelines"].items():
            pipeline["investigation"] = {
                "objective": f"Explain the missing {identifier} delivery.",
                "instructions": f"Compare {identifier} with its last run.",
            }

    return definitions


def listing(
    prefix: str, keys: tuple[str, ...] = (), *, complete: bool = True
) -> dict[str, Any]:
    return {
        "Name": CONFIG["bucket"],
        "Prefix": prefix,
        "Contents": [{"Key": key, "Size": 10} for key in keys],
        "KeyCount": len(keys),
        "IsTruncated": not complete,
    }


class FakeReader(EvidenceReader):
    """Answers from memory and records each requested read."""

    def __init__(
        self,
        respond: Callable[[str], dict[str, Any]] = listing,
        store: Path | None = None,
    ) -> None:
        super().__init__(store)
        self.respond = respond
        self.prefixes: list[str] = []
        self.objects: dict[str, bytes] = {}
        self.reads: list[str] = []

    def list_objects(self, bucket: str, prefix: str) -> dict[str, Any]:
        self.prefixes.append(prefix)
        return self.respond(prefix)

    def read_object(self, bucket: str, key: str, max_bytes: int) -> bytes:
        if key not in self.objects:
            raise EvidenceUnavailable("not_found")

        self.reads.append(key)
        return self.objects[key]
