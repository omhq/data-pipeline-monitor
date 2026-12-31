import hashlib
import re
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from datetime import time as time_of_day
from zoneinfo import ZoneInfo

from engine.records import Record
from observations.configuration import InvalidConfiguration

from .base import Node, Span
from .settings import Setting, milliseconds, text, text_or_empty, texts
from .times import iso

DAY_MS = 86_400_000
DAYS = (
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "saturday",
    "sunday",
)


def zone(value: object) -> ZoneInfo:
    try:
        return ZoneInfo(text(value))
    except OSError, ValueError, KeyError:
        raise InvalidConfiguration(
            "Use a time zone such as UTC or Europe/London"
        ) from None


def days(value: object) -> tuple[str, ...]:
    listed = texts(value)

    if not listed or not set(listed) <= set(DAYS):
        raise InvalidConfiguration(f"Use a list of {', '.join(DAYS)}")

    return listed


def times_of_day(value: object) -> tuple[time_of_day, ...]:
    listed = texts([value] if type(value) is str else value)

    if not all(
        re.fullmatch(r"([01][0-9]|2[0-3]):[0-5][0-9]", item) for item in listed
    ):
        raise InvalidConfiguration('Use times such as "09:00", in quotes')

    return tuple(time_of_day.fromisoformat(item) for item in sorted(listed))


def whole_day(value: object) -> int:
    """Read how often something repeats. Zero means that it was left out."""
    if value == "":
        return 0

    length = milliseconds(60, 86400)(value)

    if DAY_MS % length:
        raise InvalidConfiguration("A day must divide evenly by this")

    return length


def hash_length(value: object) -> int:
    if type(value) is not int or not 0 <= value <= 64:
        raise InvalidConfiguration("Use a whole number up to 64")

    return value


class Schedule(Node):
    """Times when something is due.

    Without this, nothing could notice that no file came at all.
    """

    name = "schedule"
    purpose = (
        "Say when something is due, so that you notice when nothing comes. "
        "Each due time becomes a record with name, date, and time. It reads "
        "nothing and needs no connection."
    )
    connection_type = None
    settings = (
        Setting(
            "repeat",
            "Due again after this long, counted from midnight UTC. Use this "
            "or at.",
            whole_day,
            "15m",
            "",
        ),
        Setting(
            "at",
            "Due at these times of day. Use this or repeat.",
            times_of_day,
            ["09:00"],
            (),
        ),
        Setting(
            "days",
            "Only on these days.",
            days,
            ["monday", "friday"],
            DAYS,
        ),
        Setting("timezone", "The time zone.", zone, "Europe/London", "UTC"),
        Setting(
            "format",
            "How to write the due time as a name, with strftime codes. "
            "Without it, the name is the UTC time, as in "
            "2026-01-31T09:00:00Z.",
            text_or_empty,
            "orders-%Y-%m-%d",
            "",
        ),
        Setting(
            "hash",
            "Use this many characters of the name's SHA-256 as the name. "
            "Zero keeps the name.",
            hash_length,
            24,
            0,
        ),
    )
    # A due time is known exactly, so there is nothing to wait for.
    delay = "0s"

    def prepare(self) -> None:
        if bool(self.setting["repeat"]) == bool(self.setting["at"]):
            raise InvalidConfiguration("Use either repeat or at")

    def read(self, span: Span) -> Iterator[Record]:
        for moment_ms in self.due(span):
            span.deadline.remaining()
            local = datetime.fromtimestamp(
                moment_ms / 1000, self.setting["timezone"]
            )

            if DAYS[local.weekday()] in self.setting["days"]:
                yield Record(
                    str(moment_ms),
                    moment_ms,
                    {
                        "name": self.name_of(local),
                        "date": local.date().isoformat(),
                        "time": iso(moment_ms),
                    },
                )

    def due(self, span: Span) -> Iterator[int]:
        repeat = self.setting["repeat"]

        if repeat:
            first = -(-span.start_ms // repeat) * repeat
            yield from range(first, span.end_ms, repeat)
            return

        # A local day can start up to a day before or after the UTC one.
        first = span.start_ms // DAY_MS - 1
        last = span.end_ms // DAY_MS + 1

        for number in range(first, last + 1):
            day = date(1970, 1, 1) + timedelta(days=number)

            for at in self.setting["at"]:
                local = datetime.combine(day, at, self.setting["timezone"])
                yield round(local.timestamp() * 1000)

    def name_of(self, local: datetime) -> str:
        written = (
            local.strftime(self.setting["format"])
            if self.setting["format"]
            else local.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        )
        length = self.setting["hash"]

        if not length:
            return written

        return hashlib.sha256(written.encode()).hexdigest()[:length]
