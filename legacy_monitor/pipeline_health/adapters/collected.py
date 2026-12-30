import hashlib
import json
import re
from collections.abc import Mapping
from types import MappingProxyType
from typing import Any

from observations.configuration import InvalidConfiguration, duration, fields

from ..evidence import (
    EvidenceReader,
    EvidenceUnavailable,
    Observation,
    Target,
)


class CollectedEventsAdapter:
    name = "collected_events"

    def source_options(self, value: object) -> Mapping[str, object]:
        options = fields(
            value,
            {
                "correlation_field",
                "event_field",
                "event_value",
                "settle_delay",
            },
        )

        for field in ("correlation_field", "event_field"):
            field_name = options[field]

            if type(field_name) is not str or not re.fullmatch(
                r"[A-Za-z_][A-Za-z0-9_]{0,79}", field_name
            ):
                raise InvalidConfiguration("Use a top-level JSON field name")

        event = options["event_value"]

        if type(event) is not str or not 1 <= len(event) <= 256:
            raise InvalidConfiguration("Use a nonempty event value")

        duration(options["settle_delay"], 1, 3600)
        return MappingProxyType(options)

    def resource_profile(
        self, value: object, config: dict[str, Any]
    ) -> Mapping[str, object]:
        profile = fields(
            value,
            {
                "adapter",
                "source_key",
                "connector",
                "account",
                "region",
                "location",
                "overlap",
            },
        )

        if (
            profile["adapter"] != self.name
            or profile["account"] != config["account_id"]
            or profile["region"] != config["region"]
            or profile["connector"] not in {"cloudwatch_logs", "cloudtrail"}
            or type(profile["source_key"]) is not str
            or not re.fullmatch(r"[a-f0-9]{64}", profile["source_key"])
            or type(profile["location"]) is not str
            or type(profile["overlap"]) is not int
        ):
            raise InvalidConfiguration("Invalid collected evidence profile")

        return MappingProxyType(profile)

    def resolve(
        self,
        resource: str,
        profile: Mapping[str, object],
        options: Mapping[str, object],
        delivery_id: str,
        account: str,
    ) -> Target:
        settle = duration(options["settle_delay"], 1, 3600)
        overlap = profile["overlap"]

        if (
            type(overlap) is not int
            or account != profile["account"]
            or settle > overlap
        ):
            raise InvalidConfiguration(
                "Collection overlap must cover settle_delay"
            )

        scope = hashlib.sha256(
            json.dumps(
                {
                    key: value
                    for key, value in profile.items()
                    if key != "overlap"
                },
                sort_keys=True,
            ).encode()
        ).hexdigest()
        return Target(
            self.name,
            resource,
            scope,
            {
                "source_key": str(profile["source_key"]),
                "connector": str(profile["connector"]),
                "region": str(profile["region"]),
                "location": str(profile["location"]),
                "correlation_value": delivery_id,
                **{key: str(value) for key, value in options.items()},
            },
        )

    def observe(
        self,
        target: Target,
        reader: EvidenceReader,
        *,
        start: int,
        end: int,
        now: int,
    ) -> Observation:
        limitation = (
            "This checks a configured JSON event in collected evidence. "
            "It does not prove that a queue message was consumed, a file "
            "loaded correctly, or a record never occurred outside coverage."
        )
        settle = duration(target.location["settle_delay"], 1, 3600)

        if now < end + settle * 1000:
            return Observation(
                {"exists": None, "waiting_for_collection": True},
                "unavailable",
                "event_ingestion_allowance_not_elapsed",
                limitation,
            )

        try:
            result = reader.find_event(target, start, end, settle)
        except EvidenceUnavailable:
            return Observation(
                {"exists": None},
                "unavailable",
                "collected_evidence_unavailable",
                limitation,
            )

        if result["exists"] is True:
            return Observation(
                {
                    "exists": True,
                    "event_id": result.get("event_id"),
                    "event_timestamp_ms": result.get("event_timestamp_ms"),
                },
                result["status"],
                "configured_event_found",
                limitation,
            )

        complete = result["status"] == "complete"
        return Observation(
            {"exists": False if complete else None},
            "complete" if complete else "partial",
            "configured_event_not_found" if complete else result["reason"],
            limitation,
        )
