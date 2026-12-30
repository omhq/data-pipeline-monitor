import json

from observations.configuration import InvalidConfiguration, fields

LIMITS = {"objective": 4000, "instructions": 8000}


def validate_investigation(value: object) -> dict[str, str]:
    """Check optional context that events carry for an investigator."""
    settings = dict(fields(value, set(), set(LIMITS)))

    if not settings:
        raise InvalidConfiguration("Investigation context is empty")

    for key, text in settings.items():
        maximum = LIMITS[key]

        if type(text) is not str or not text.strip() or len(text) > maximum:
            raise InvalidConfiguration("Invalid investigation " + key)
        if len(json.dumps(text, ensure_ascii=False).encode()) > maximum * 2:
            raise InvalidConfiguration(
                "Investigation " + key + " exceeds byte limit"
            )

    return settings
