import hashlib
import re
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from datetime import time as time_of_day
from zoneinfo import ZoneInfo

from engine.records import Record
from observations.configuration import InvalidConfiguration
from observations.settings import (
    DAY_MS,
    Setting,
    text,
    text_or_empty,
    texts,
    whole_day,
)

from .base import Reader, Span
from .times import iso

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


@dataclass(frozen=True)
class Due:
    """When something is due: again and again, or at times of day."""

    repeat_ms: int = 0
    at: tuple[time_of_day, ...] = ()


def due_times(value: object) -> Due:
    if type(value) is str and re.fullmatch(r"[0-9]+[smh]", value):
        return Due(repeat_ms=whole_day(value))

    listed = texts([value] if type(value) is str else value)

    if not listed or not all(
        re.fullmatch(r"([01][0-9]|2[0-3]):[0-5][0-9]", item) for item in listed
    ):
        raise InvalidConfiguration(
            'Use how often, such as 15m, or times such as "09:00", in quotes'
        )

    return Due(
        at=tuple(time_of_day.fromisoformat(item) for item in sorted(listed))
    )


def hash_length(value: object) -> int:
    if type(value) is not int or not 0 <= value <= 64:
        raise InvalidConfiguration("Use a whole number up to 64")

    return value


class Schedule(Reader):
    """Times when something is due.

    Without this, nothing could notice that no file came at all.
    """

    name = "schedule"
    purpose = (
        "Say when something is due, so that you notice when nothing comes. "
        "Each due time becomes a record with name, date, and time. It reads "
        "nothing and needs no connector."
    )
    main = Setting(
        "schedule",
        "How often, counted from midnight UTC, or a list of times of day.",
        due_times,
        ["09:00"],
    )
    settings = (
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
        repeat = self.setting["schedule"].repeat_ms

        if repeat:
            first = -(-span.start_ms // repeat) * repeat
            yield from range(first, span.end_ms, repeat)
            return

        # A local day can start up to a day before or after the UTC one.
        first = span.start_ms // DAY_MS - 1
        last = span.end_ms // DAY_MS + 1

        for number in range(first, last + 1):
            day = date(1970, 1, 1) + timedelta(days=number)

            for at in self.setting["schedule"].at:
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
