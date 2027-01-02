from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass
from fractions import Fraction
from typing import Any, Literal

from .graph import Path
from .matching import same
from .records import as_number, show_number

type Order = tuple[int, str, str]
type Latest = dict[str, tuple[Order, Mapping[str, Any]]]
type Verdict = bool | None

OWN: Path = ()
ITSELF = ""
MAX_NAMED = 3


@dataclass(frozen=True)
class Change:
    """A moment when something a rule looks at became different."""

    time_ms: int
    order: Order
    path: Path
    member: str
    event: str | None = None
    values: Mapping[str, Any] | None = None
    present: bool = True


@dataclass(frozen=True)
class Measure(ABC):
    """A number about all the things a path leads to."""

    path: Path

    @property
    def events(self) -> frozenset[str]:
        return frozenset()

    @abstractmethod
    def amount(self, latest: Latest) -> Fraction | None:
        """Return what one thing adds, or None when it cannot be read."""


@dataclass(frozen=True)
class Members(Measure):
    def amount(self, latest: Latest) -> Fraction | None:
        return Fraction(1)


@dataclass(frozen=True)
class Having(Measure):
    any_of: tuple[str, ...]

    @property
    def events(self) -> frozenset[str]:
        return frozenset(self.any_of)

    def amount(self, latest: Latest) -> Fraction | None:
        return Fraction(any(event in latest for event in self.any_of))


@dataclass(frozen=True)
class Total(Measure):
    event: str
    value: str

    @property
    def events(self) -> frozenset[str]:
        return frozenset((self.event,))

    def amount(self, latest: Latest) -> Fraction | None:
        if self.event not in latest:
            return Fraction(0)

        return as_number(latest[self.event][1].get(self.value))


class Situation:
    """What is known about one thing, updated by changes in time order."""

    def __init__(self, measures: tuple[Measure, ...]) -> None:
        self.states: dict[tuple[Path, str], Latest] = {}
        self.measures = measures
        self.totals = {measure: Fraction(0) for measure in measures}
        self.unreadable = {measure: 0 for measure in measures}

    @property
    def own(self) -> Latest:
        return self.states.get((OWN, ITSELF), {})

    def count(self, change: Change, direction: int) -> None:
        latest = self.states.get((change.path, change.member))

        if latest is None:
            return

        for measure in self.measures:
            if measure.path != change.path:
                continue

            amount = measure.amount(latest)

            if amount is None:
                self.unreadable[measure] += direction
            else:
                self.totals[measure] += direction * amount

    def apply(self, change: Change) -> None:
        key = (change.path, change.member)
        self.count(change, -1)

        if not change.present:
            self.states.pop(key, None)
            return

        latest = self.states.setdefault(key, {})

        if change.event is not None:
            latest[change.event] = (change.order, change.values or {})

        self.count(change, 1)

    def read(self, measure: Measure) -> Fraction | None:
        if self.unreadable[measure]:
            return None

        return self.totals[measure]


@dataclass(frozen=True)
class EventValue:
    """A value kept from the latest event of the thing itself."""

    event: str
    value: str

    def read(self, situation: Situation) -> object:
        latest = situation.own.get(self.event)
        return None if latest is None else latest[1].get(self.value)

    def describe(self) -> str:
        return f"{self.event} {self.value}"


@dataclass(frozen=True)
class Measured:
    measure: Measure
    text: str

    def read(self, situation: Situation) -> object:
        return situation.read(self.measure)

    def describe(self) -> str:
        return self.text


@dataclass(frozen=True)
class Fixed:
    value: str | int | float | bool

    def read(self, situation: Situation) -> object:
        return self.value

    def describe(self) -> str:
        return show(self.value)


type Expression = EventValue | Measured | Fixed


def show(value: object) -> str:
    if type(value) is Fraction:
        return show_number(value)
    if type(value) in (int, float):
        number = as_number(value)
        return str(value) if number is None else show_number(number)
    if type(value) is str:
        return value[:77] + "..." if len(value) > 80 else value or "empty"

    return "missing" if value is None else str(value).lower()


class Condition(ABC):
    """What a rule wants to be true.

    A new kind of rule is a new subclass and an entry in the parser. It never
    needs to know where the records came from.
    """

    # True when it can only become true once, so success is reported early.
    settles_early = False
    # False when success says nothing, such as a problem that never happened.
    reports_success = True

    @property
    def own_events(self) -> frozenset[str]:
        return frozenset()

    @property
    def measures(self) -> tuple[Measure, ...]:
        return ()

    @abstractmethod
    def verdict(self, situation: Situation) -> Verdict:
        """Return None when the evidence is there but cannot be read."""

    @abstractmethod
    def describe(self, situation: Situation, verdict: Verdict) -> str: ...


@dataclass(frozen=True)
class Expect(Condition):
    """One of these events must happen to the thing."""

    any_of: tuple[str, ...]
    settles_early = True

    @property
    def own_events(self) -> frozenset[str]:
        return frozenset(self.any_of)

    def verdict(self, situation: Situation) -> Verdict:
        return any(event in situation.own for event in self.any_of)

    def describe(self, situation: Situation, verdict: Verdict) -> str:
        if verdict:
            happened = [item for item in self.any_of if item in situation.own]
            return " and ".join(happened)

        return "not " + " or ".join(self.any_of)


@dataclass(frozen=True)
class ExpectEvery(Condition):
    """One of these events must happen to every linked thing."""

    path: Path
    link: str
    any_of: tuple[str, ...]

    @property
    def measures(self) -> tuple[Measure, ...]:
        return Members(self.path), Having(self.path, self.any_of)

    def verdict(self, situation: Situation) -> Verdict:
        members, having = (situation.read(m) for m in self.measures)
        # Nothing linked proves nothing, so it is not a success.
        return members == having if members else None

    def describe(self, situation: Situation, verdict: Verdict) -> str:
        members, having = (show(situation.read(m)) for m in self.measures)

        if verdict is None:
            return f"nothing found through {self.link}"

        text = f"{having} of {members} {self.link} " + " or ".join(self.any_of)
        return (
            text if verdict else f"{text} (missing: {self.lacking(situation)})"
        )

    def lacking(self, situation: Situation) -> str:
        """Name a few of the linked things that are still waited for."""
        names = sorted(
            # Members are "thing:ID", or "unseen:step:name:value".
            member.split(":", 3 if member.startswith("unseen:") else 1)[-1]
            for (path, member), latest in situation.states.items()
            if path == self.path
            and not any(event in latest for event in self.any_of)
        )
        shown = ", ".join(show(name) for name in names[:MAX_NAMED])
        more = len(names) - MAX_NAMED
        return f"{shown} and {more:,} more" if more > 0 else shown


@dataclass(frozen=True)
class Never(Condition):
    """This event must not happen, unless a later event clears it."""

    event: str
    cleared_by: tuple[str, ...] = ()
    reports_success = False

    @property
    def own_events(self) -> frozenset[str]:
        return frozenset((self.event, *self.cleared_by))

    def verdict(self, situation: Situation) -> Verdict:
        own = situation.own

        if self.event not in own:
            return True

        return any(
            event in own and own[event][0] > own[self.event][0]
            for event in self.cleared_by
        )

    def describe(self, situation: Situation, verdict: Verdict) -> str:
        if not verdict:
            return self.event

        return f"{self.event}, then " + " or ".join(
            event for event in self.cleared_by if event in situation.own
        )


def as_comparable(value: object) -> object:
    """Let the text "12" from a database equal the number 12."""
    if type(value) is bool or type(value) is Fraction:
        return value

    number = as_number(value)
    return value if number is None else number


@dataclass(frozen=True)
class Comparison:
    name: Literal[
        "equals",
        "not_equals",
        "more_than",
        "less_than",
        "at_least",
        "at_most",
    ]
    expected: Expression

    def holds(self, value: object, situation: Situation) -> Verdict:
        left = as_comparable(value)
        right = as_comparable(self.expected.read(situation))

        if left is None or right is None:
            return None
        if self.name in ("equals", "not_equals"):
            return same(left, right) is (self.name == "equals")
        if type(left) is not Fraction or type(right) is not Fraction:
            return None

        return {
            "more_than": left > right,
            "less_than": left < right,
            "at_least": left >= right,
            "at_most": left <= right,
        }[self.name]

    def describe(self, situation: Situation) -> str:
        words = {"equals": "", "not_equals": "not "}.get(
            self.name, self.name.replace("_", " ") + " "
        )
        value = self.expected

        if isinstance(value, Fixed):
            return words + value.describe()

        return f"{words}{show(value.read(situation))} ({value.describe()})"


@dataclass(frozen=True)
class Compare(Condition):
    """A value about the thing, or about everything linked to it."""

    value: Expression
    comparisons: tuple[Comparison, ...]

    @property
    def expressions(self) -> tuple[Expression, ...]:
        return (self.value, *(item.expected for item in self.comparisons))

    @property
    def own_events(self) -> frozenset[str]:
        return frozenset(
            item.event
            for item in self.expressions
            if isinstance(item, EventValue)
        )

    @property
    def measures(self) -> tuple[Measure, ...]:
        return tuple(
            dict.fromkeys(
                item.measure
                for item in self.expressions
                if isinstance(item, Measured)
            )
        )

    def verdict(self, situation: Situation) -> Verdict:
        value = self.value.read(situation)
        results = [item.holds(value, situation) for item in self.comparisons]

        if False in results:
            return False

        return None if None in results else True

    def describe(self, situation: Situation, verdict: Verdict) -> str:
        text = f"{self.value.describe()} is {show(self.value.read(situation))}"

        if verdict:
            return text

        wanted = " and ".join(
            item.describe(situation) for item in self.comparisons
        )
        return f"{text}, expected {wanted}"
