from dataclasses import dataclass

from .records import Finding
from .store import Happening, Store

MAX_STEPS = 10


@dataclass(frozen=True)
class Trace:
    """What happened to the thing that a finding is about, in time order.

    It is read when asked for, so it also shows what came after the finding,
    such as a late file that did arrive.
    """

    steps: tuple[Happening, ...]
    complete: bool


def read_trace(store: Store, finding: Finding) -> Trace:
    """Read the steps nearest to the finding, before and after it."""
    found = (
        finding.pipeline,
        finding.details["thing_kind"],
        finding.thing,
        finding.at_ms,
        MAX_STEPS + 1,
    )
    before = store.steps_until(*found)
    after = store.steps_after(*found)
    return Trace(
        (*before[-MAX_STEPS:], *after[:MAX_STEPS]),
        len(before) <= MAX_STEPS and len(after) <= MAX_STEPS,
    )
