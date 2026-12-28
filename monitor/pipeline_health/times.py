import re
from datetime import UTC, datetime

from observations.configuration import InvalidConfiguration


def timestamp(value: object) -> int:
    if type(value) is not str or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", value
    ):
        raise InvalidConfiguration("Use a UTC timestamp with seconds and Z")

    try:
        result = int(datetime.fromisoformat(value).timestamp())
    except ValueError, OverflowError:
        raise InvalidConfiguration("Invalid UTC timestamp") from None

    if result < 1:
        raise InvalidConfiguration("Timestamp must follow the Unix epoch")

    return result


def utc_text(value: int) -> str:
    return datetime.fromtimestamp(value, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
