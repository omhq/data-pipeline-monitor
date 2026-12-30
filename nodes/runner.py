import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from itertools import batched

from collector.execution import CollectionError, Deadline
from engine.engine import Engine, Intake
from engine.records import Batch, Finding

from .base import Node, Span
from .errors import NodeError, TooMuch

LOGGER = logging.getLogger(__name__)
BATCH_RECORDS = 500
READ_SECONDS = 60
SHORTEST_SPAN_MS = 1000


@dataclass
class SourceState:
    """How reading one source is going."""

    next_read_ms: int = 0
    span_ms: int | None = None
    behind: bool = False
    problem: str | None = None
    hint: str = ""
    problem_since_ms: int | None = None
    intake: Intake = field(default_factory=Intake)


class Runner:
    """Look at every node in turn and give what it says to the engine.

    The engine's saved progress is the only bookmark. A read that fails part
    way moves nothing, and is simply done again.
    """

    def __init__(
        self,
        engine: Engine,
        nodes: Mapping[str, Node],
        read_seconds: float = READ_SECONDS,
        after_look: Callable[[], None] | None = None,
    ) -> None:
        self.engine = engine
        self.nodes = nodes
        self.read_seconds = read_seconds
        self.after_look = after_look
        self.states = {name: SourceState() for name in nodes}

    @property
    def behind(self) -> bool:
        """True while there is more to read right away."""
        return any(state.behind for state in self.states.values())

    def tick(self, now_ms: int) -> list[Finding]:
        for name, node in self.nodes.items():
            state = self.states[name]

            if now_ms >= state.next_read_ms or state.behind:
                self.look(name, node, state, now_ms)

                if self.after_look is not None:
                    self.after_look()

        return self.engine.check()

    def look(
        self, name: str, node: Node, state: SourceState, now_ms: int
    ) -> None:
        state.next_read_ms = now_ms + node.setting["every"]
        state.behind = False
        progress = self.engine.store.progress().get(name)

        if progress is None:
            progress = now_ms - node.setting["lookback"] - 1
            self.engine.take(Batch(name, (), progress))

        longest = node.setting["step"]
        length = state.span_ms or longest
        start = progress + 1
        end = min(start + length, now_ms)

        if end <= start:
            return

        span = Span(start, end, Deadline(self.read_seconds))

        try:
            for records in batched(node.records(span), BATCH_RECORDS):
                self.count(state, self.engine.take(Batch(name, records)))
        except (NodeError, CollectionError) as error:
            if isinstance(error, TooMuch) or (
                isinstance(error, CollectionError)
                and error.code == "execution_timeout"
            ):
                state.span_ms = max(SHORTEST_SPAN_MS, (end - start) // 2)
                # Try the shorter time right away, unless it can't shrink.
                state.behind = state.span_ms < end - start

            hint = error.hint if isinstance(error, NodeError) else ""
            self.failed(name, state, error.code, hint, now_ms)
            return
        except Exception as error:
            # A mistake in one node must not stop the others.
            kind = type(error).__name__
            self.failed(name, state, "unexpected_failure", kind, now_ms)
            return

        settled = now_ms - node.setting["delay"]
        self.engine.take(Batch(name, (), max(progress, min(end, settled) - 1)))
        state.behind = end < settled
        state.span_ms = min(length * 2, longest)
        state.problem = None
        state.hint = ""
        state.problem_since_ms = None

    def failed(
        self,
        name: str,
        state: SourceState,
        code: str,
        hint: str,
        now_ms: int,
    ) -> None:
        if state.problem != code:
            LOGGER.warning("Source %s can't be read: %s", name, code)

        if state.problem is None:
            state.problem_since_ms = now_ms

        state.problem = code
        state.hint = hint

    @staticmethod
    def count(state: SourceState, intake: Intake) -> None:
        total = state.intake
        total.new += intake.new
        total.repeated += intake.repeated
        total.unmatched += intake.unmatched
        total.late += intake.late
        total.unnamed += intake.unnamed
