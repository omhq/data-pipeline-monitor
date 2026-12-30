from collections.abc import Iterable
from dataclasses import dataclass
from itertools import groupby
from operator import attrgetter
from typing import Literal

from .rules import Change, Condition, Situation, Verdict

type Outcome = Literal["ok", "problem", "unclear"]

OUTCOMES: dict[Verdict, Outcome] = {
    True: "ok",
    False: "problem",
    None: "unclear",
}


@dataclass(frozen=True)
class Conclusion:
    at_ms: int
    outcome: Outcome
    message: str
    recovered: bool


@dataclass(frozen=True)
class Judgement:
    """What is certain so far, and when it is worth looking again."""

    conclusions: tuple[Conclusion, ...] = ()
    look_again_at_ms: int | None = None


def judge(
    condition: Condition,
    start_ms: int,
    within_ms: int,
    changes: Iterable[Change],
    known_until_ms: int,
) -> Judgement:
    """Replay the changes in time order and note when the answer changes.

    The result depends only on the arguments. Nothing after
    ``known_until_ms`` is used, because older records may still be missing.
    """
    if start_ms > known_until_ms:
        return Judgement(look_again_at_ms=start_ms)

    deadline = start_ms + within_ms
    situation = Situation(condition.measures)
    conclusions: list[Conclusion] = []
    decided = False
    current: Outcome | None = None

    def conclude(at_ms: int) -> None:
        nonlocal current, decided
        decided = True
        verdict = condition.verdict(situation)
        outcome = OUTCOMES[verdict]

        if outcome == current:
            return

        recovered = outcome == "ok" and bool(conclusions)
        current = outcome

        if outcome == "ok" and not (recovered or condition.reports_success):
            return

        conclusions.append(
            Conclusion(
                at_ms,
                outcome,
                condition.describe(situation, verdict),
                recovered,
            )
        )

    ordered = sorted(changes, key=attrgetter("time_ms", "order"))

    for time_ms, group in groupby(ordered, attrgetter("time_ms")):
        if not decided and time_ms > deadline:
            if deadline > known_until_ms:
                return Judgement(tuple(conclusions), deadline)

            conclude(deadline)

        if time_ms > known_until_ms:
            return Judgement(tuple(conclusions), time_ms)

        for change in group:
            situation.apply(change)

        if decided:
            conclude(time_ms)
        elif condition.settles_early and condition.verdict(situation):
            conclude(max(time_ms, start_ms))

    if not decided:
        if deadline > known_until_ms:
            return Judgement(tuple(conclusions), deadline)

        conclude(deadline)

    return Judgement(tuple(conclusions))
