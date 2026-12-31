import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from itertools import batched

from collector.execution import CollectionError, Deadline
from connectors.errors import ReadError, TooMuch
from engine.engine import Engine, Intake
from engine.records import Batch, Finding
from readers.base import Span

from .node import Node

LOGGER = logging.getLogger(__name__)
BATCH_RECORDS = 500
READ_SECONDS = 60
SHORTEST_SPAN_MS = 1000


@dataclass
class NodeState:
    """How reading one node is going."""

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
        self.states = {name: NodeState() for name in nodes}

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
        self, name: str, node: Node, state: NodeState, now_ms: int
    ) -> None:
        state.next_read_ms = now_ms + node.setting["every"]
        state.behind = False
        progress = self.engine.store.progress().get(name)

        if progress is None:
            progress = node.first_read(now_ms) - 1
            self.engine.take(Batch(name, (), progress))

        longest = node.setting["step"]
        length = state.span_ms or longest
        settled = node.read_through(now_ms)
        window = node.setting["window"]

        if window:
            # A total only means something for the whole window.
            start = -(-(progress + 1) // window) * window
            end = start + window
            latest = settled
        else:
            start = progress + 1
            end = min(start + length, now_ms)
            latest = now_ms

        if not start < end <= latest:
            return

        span = Span(start, end, Deadline(self.read_seconds))

        try:
            for records in batched(node.records(span), BATCH_RECORDS):
                self.count(state, self.engine.take(Batch(name, records)))
        except (ReadError, CollectionError) as error:
            too_much = isinstance(error, TooMuch) or (
                isinstance(error, CollectionError)
                and error.code == "execution_timeout"
            )

            if too_much and not window:
                state.span_ms = max(SHORTEST_SPAN_MS, (end - start) // 2)
                # Try the shorter time right away, unless it can't shrink.
                state.behind = state.span_ms < end - start

            hint = error.hint if isinstance(error, ReadError) else ""
            self.failed(name, state, error.code, hint, now_ms)
            return
        except Exception as error:
            # A mistake in one node must not stop the others.
            kind = type(error).__name__
            self.failed(name, state, "unexpected_failure", kind, now_ms)
            return

        self.engine.take(Batch(name, (), max(progress, min(end, settled) - 1)))
        state.behind = end < settled
        state.span_ms = min(length * 2, longest)
        state.problem = None
        state.hint = ""
        state.problem_since_ms = None

    def failed(
        self,
        name: str,
        state: NodeState,
        code: str,
        hint: str,
        now_ms: int,
    ) -> None:
        if state.problem != code:
            LOGGER.warning("Node %s can't be read: %s", name, code)

        if state.problem is None:
            state.problem_since_ms = now_ms

        state.problem = code
        state.hint = hint

    @staticmethod
    def count(state: NodeState, intake: Intake) -> None:
        total = state.intake
        total.new += intake.new
        total.repeated += intake.repeated
        total.unmatched += intake.unmatched
        total.late += intake.late
        total.unnamed += intake.unnamed
