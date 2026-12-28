import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

import yaml

from monitor.pipeline_health.evidence import EvidenceReader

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
    guide = (ROOT / "docs/OBSERVATION_CONFIG.md").read_text()
    section = guide.split("## Pipeline delivery expectations", 1)[1]
    return [
        yaml.safe_load(block)
        for block in re.findall(r"```yaml\n(.*?)\n```", section, re.S)
    ]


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
    """Answers listings from memory and records each requested prefix."""

    def __init__(
        self,
        respond: Callable[[str], dict[str, Any]] = listing,
        store: Path | None = None,
    ) -> None:
        super().__init__(store)
        self.respond = respond
        self.prefixes: list[str] = []

    def list_objects(self, bucket: str, prefix: str) -> dict[str, Any]:
        self.prefixes.append(prefix)
        return self.respond(prefix)
