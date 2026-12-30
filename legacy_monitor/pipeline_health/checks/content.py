from observations.content.files import MAX_BYTES
from observations.content.inspection import Finding, inspect
from observations.content.rules import ContentRules

from ..evidence import (
    EvidenceReader,
    EvidenceUnavailable,
    Observation,
    Status,
    Target,
)

LIMITATION = (
    "This checks the configured rows and fields only. It does not establish "
    "that every value is correct or that the data arrived before the deadline."
)


def evaluate(
    target: Target,
    observation: Observation,
    rules: ContentRules,
    reader: EvidenceReader,
) -> tuple[Status, str, Finding | None]:
    """Judge the contents of a file that is known to be present."""
    size = observation.facts.get("size_bytes")

    if type(size) is not int or size > MAX_BYTES:
        return "unknown", "object_too_large", None

    try:
        body = reader.read_object(
            target.location["bucket"], target.location["key"], MAX_BYTES
        )
    except EvidenceUnavailable:
        return "unknown", "object_contents_unavailable", None

    finding = inspect(body, rules)

    if finding.problems:
        return "fail", "contents_not_as_expected", finding
    if finding.unusual:
        return "warn", "contents_unusual", finding

    return "pass", "contents_as_expected", finding
