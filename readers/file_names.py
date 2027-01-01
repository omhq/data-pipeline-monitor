import re
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

from observations.configuration import InvalidConfiguration, name

PLACE = re.compile(r"\{([^{}]*)\}")
# Parts of a date, largest first, and how each one looks in a name.
DATE_PARTS = {"%Y": r"\d{4}", "%m": r"\d{2}", "%d": r"\d{2}", "%H": r"\d{2}"}
DATE_PART = re.compile(r"%.")
HOUR = timedelta(hours=1)


class FileName:
    """A file name with places in it, such as ``out/{order_id}.json``.

    The first place can hold a date, such as ``{day:%Y-%m-%d}``. Then only
    the folders for the dates that matter need to be listed.
    """

    def __init__(self, template: str, taken: set[str]) -> None:
        # Every second part is the name of a place.
        parts = PLACE.split(template)
        places = [part.partition(":") for part in parts[1::2]]
        names = [place for place, _, _ in places]

        for place in names:
            if name(place) in taken or names.count(place) > 1:
                raise InvalidConfiguration(f"Use another name than {place}")
        if any(colon for _, colon, _ in places[1:]):
            raise InvalidConfiguration("Only the first place can be a date")

        self.start = parts[0]
        self.after_date = parts[2] if places else ""
        self.date = places[0][2] if places and places[0][1] else None
        self.one_folder = "/" not in "".join(parts[2::2])
        pattern = re.escape(parts[0])

        for (place, _, date), rest in zip(places, parts[2::2]):
            value = date_pattern(date) if date else "[^/]+"
            pattern += f"(?P<{place}>{value}){re.escape(rest)}"

        if self.date is not None:
            date_pattern(self.date)

        self.pattern = re.compile(pattern)

    def read(self, key: str) -> dict[str, str] | None:
        found = self.pattern.fullmatch(key)
        return None if found is None else found.groupdict()

    def starts(self, first_ms: int, last_ms: int) -> Iterator[str]:
        """List how the names start for files dated in this time."""
        if self.date is None:
            yield self.start
            return

        at = datetime.fromtimestamp(first_ms / 1000, UTC).replace(
            minute=0, second=0, microsecond=0
        )
        last = datetime.fromtimestamp(last_ms / 1000, UTC)
        before = None

        while at <= last:
            found = self.start + at.strftime(self.date) + self.after_date

            if found != before:
                yield found

            before = found
            at += HOUR


def date_pattern(date: str) -> str:
    used = DATE_PART.findall(date)

    if not used or used != list(DATE_PARTS)[: len(used)]:
        raise InvalidConfiguration(
            "Write a date with %Y, %m, %d, and %H, in that order, such as "
            "{day:%Y-%m-%d}"
        )

    pattern = re.escape(date)

    for part, digits in DATE_PARTS.items():
        pattern = pattern.replace(re.escape(part), digits)

    return pattern
