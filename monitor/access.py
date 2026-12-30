import re
from pathlib import Path
from typing import Any

from aws_access.configuration import AccessPolicy, CredentialError
from observations.configuration import InvalidConfiguration, fields
from observations.yaml import load_yaml

ACCESS_FILENAME = "access.yaml"
CREDENTIALS_FILENAME = "aws.json"
REQUIRED = {"version", "account_id", "region", "bucket", "log_group"}
OPTIONAL = {
    "alert_topic_arn",
    "authentication",
    "cloudtrail_resource_names",
    "collection_log_groups",
    "health_resources",
    "heartbeat_name",
}
FOLDERS = {"pipeline_input": "input/", "pipeline_output": "output/"}


def load_access(path: Path) -> dict[str, Any]:
    """Read what the monitor may use, filling in the usual S3 folders."""
    access = fields(load_yaml(path), REQUIRED, OPTIONAL)

    if type(access["version"]) is not int or access["version"] != 1:
        raise InvalidConfiguration(f"{ACCESS_FILENAME} requires version 1")

    authentication = access.get("authentication", {})

    if type(authentication) is not dict:
        raise InvalidConfiguration("authentication needs named settings")
    if "source" not in authentication:
        authentication = {
            "source": "file",
            "path": str(path.parent.resolve() / CREDENTIALS_FILENAME),
            **authentication,
        }

    access = {**access, "authentication": authentication}
    access.setdefault(
        "health_resources",
        {
            name: {
                "adapter": "s3_object",
                "bucket": access["bucket"],
                "region": access["region"],
                "prefix": prefix,
            }
            for name, prefix in FOLDERS.items()
        },
    )

    try:
        AccessPolicy.load(access)
    except CredentialError:
        raise InvalidConfiguration(
            f"{ACCESS_FILENAME}: check account_id (12 digits, in quotes), "
            "region, and authentication"
        ) from None

    topic = access.get("alert_topic_arn")

    if topic is not None and (
        type(topic) is not str
        or not re.fullmatch(
            rf"arn:aws:sns:{access['region']}:{access['account_id']}:"
            r"[A-Za-z0-9_-]{1,256}",
            topic,
        )
    ):
        raise InvalidConfiguration(
            "alert_topic_arn must be an SNS topic in the same account "
            "and region"
        )

    heartbeat = access.get("heartbeat_name")

    if heartbeat is not None and (
        type(heartbeat) is not str
        or not re.fullmatch(r"[a-z][a-z0-9-]{2,39}", heartbeat)
    ):
        raise InvalidConfiguration("Invalid heartbeat_name")

    return access
