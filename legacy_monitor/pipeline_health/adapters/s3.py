import hashlib
import json
import re
from collections.abc import Mapping
from types import MappingProxyType
from typing import Any

from observations.configuration import InvalidConfiguration, fields

from ..evidence import (
    EvidenceReader,
    EvidenceUnavailable,
    Observation,
    Target,
)


def key_presence(
    response: dict[str, Any], bucket: str, key: str
) -> tuple[int | None, bool]:
    """Return a listed key's size and whether the page is conclusive."""
    contents = response.get("Contents", [])

    if type(contents) is not list or any(
        type(item) is not dict
        or type(item.get("Key")) is not str
        or type(item.get("Size")) is not int
        or item["Size"] < 0
        for item in contents
    ):
        raise EvidenceUnavailable("invalid_object_listing")
    if (
        response.get("Name", bucket) != bucket
        or response.get("Prefix", key) != key
        or response.get("KeyCount", len(contents)) != len(contents)
    ):
        raise EvidenceUnavailable("invalid_object_listing")

    # Missing completion metadata cannot establish absence of an object.
    complete = (
        response.get("IsTruncated") is False
        and type(response.get("KeyCount")) is int
        and response.get("Name") == bucket
        and response.get("Prefix") == key
        and not response.get("CommonPrefixes")
        and not response.get("NextContinuationToken")
        and all(item["Key"].startswith(key) for item in contents)
    )
    sizes = [item["Size"] for item in contents if item["Key"] == key]
    return sizes[0] if sizes else None, complete


class S3ObjectAdapter:
    name = "s3_object"

    def source_options(self, value: object) -> Mapping[str, object]:
        options = fields(value, {"key_template"})
        template = options["key_template"]

        if (
            type(template) is not str
            or template.count("{delivery_id}") != 1
            or not re.fullmatch(r"[A-Za-z0-9_./{}:-]{1,900}", template)
            or template.startswith("/")
            or template.endswith("/")
            or any(part in {".", "..", ""} for part in template.split("/"))
            or "{" in template.replace("{delivery_id}", "")
            or "}" in template.replace("{delivery_id}", "")
        ):
            raise InvalidConfiguration("Use a relative key with {delivery_id}")

        return MappingProxyType(options)

    def resource_profile(
        self,
        value: object,
        config: dict[str, Any],
    ) -> Mapping[str, object]:
        profile = fields(value, {"adapter", "bucket", "region", "prefix"})

        if (
            profile["adapter"] != self.name
            or profile["bucket"] != config["bucket"]
            or profile["region"] != config["region"]
            or type(profile["prefix"]) is not str
        ):
            raise InvalidConfiguration(
                "Evidence profile exceeds the installed AWS scope"
            )

        self.resolve(
            "validation",
            profile,
            {"key_template": "{delivery_id}"},
            "scope-probe",
            config["account_id"],
        )
        return MappingProxyType(profile)

    def resolve(
        self,
        resource: str,
        profile: Mapping[str, object],
        options: Mapping[str, object],
        delivery_id: str,
        account: str,
    ) -> Target:
        values = fields(
            dict(profile), {"adapter", "bucket", "region", "prefix"}
        )

        if values["adapter"] != self.name or any(
            type(values[field]) is not str
            for field in ("bucket", "region", "prefix")
        ):
            raise InvalidConfiguration("Invalid approved S3 resource")

        prefix = str(values["prefix"])
        template = options["key_template"]

        if type(template) is not str:
            raise InvalidConfiguration("Invalid S3 key template")

        key = prefix + template.replace("{delivery_id}", delivery_id)

        if (
            not prefix.endswith("/")
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/:-]{0,1023}", key)
            or any(part in {".", "..", ""} for part in key.split("/"))
        ):
            raise InvalidConfiguration("Invalid resolved object key")

        scope = hashlib.sha256(
            json.dumps({"account": account, **values}, sort_keys=True).encode()
        ).hexdigest()
        return Target(
            self.name,
            resource,
            scope,
            {
                "bucket": str(values["bucket"]),
                "region": str(values["region"]),
                "key": key,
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
        bucket = target.location["bucket"]
        key = target.location["key"]
        limitation = (
            "Presence does not establish content validity, completeness, "
            "original input identity, or arrival before the deadline."
        )

        try:
            size, complete = key_presence(
                reader.list_objects(bucket, key), bucket, key
            )
        except EvidenceUnavailable:
            return Observation(
                {"exists": None},
                "unavailable",
                "object_listing_unavailable",
                limitation,
            )

        facts: dict[str, bool | int | str | None] = {
            "exists": True
            if size is not None
            else (False if complete else None)
        }

        if size is not None:
            facts["size_bytes"] = size

        return Observation(
            facts,
            "complete" if complete else "partial",
            "object_listing_complete"
            if complete
            else "object_listing_incomplete",
            limitation,
        )
