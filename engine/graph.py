from collections.abc import Iterable
from dataclasses import dataclass
from typing import Protocol

BY_ID = ""


@dataclass(frozen=True)
class Hop:
    """One link followed in one direction, between two kinds of thing."""

    link: str
    forward: bool
    near: str
    far: str

    def reversed(self) -> Hop:
        return Hop(self.link, not self.forward, self.far, self.near)


type Path = tuple[Hop, ...]


@dataclass(frozen=True)
class LinkEnd:
    """How a record names a thing: by its ID, or by a value it is known by."""

    by: str
    value: str
    time_ms: int


@dataclass(frozen=True)
class Unseen:
    """A linked thing that is named, but that no event has mentioned yet."""

    key: str
    since_ms: int
    until_ms: int | None


class LinkReader(Protocol):
    def names_of(self, kind: str, thing: str) -> Iterable[LinkEnd]: ...

    def things_named(
        self, kind: str, name: str, value: str
    ) -> Iterable[tuple[str, int]]: ...

    def far_ends(self, hop: Hop, by: str, value: str) -> Iterable[LinkEnd]: ...


def follow(
    reader: LinkReader, thing: str, path: Path
) -> tuple[dict[str, int], list[Unseen]]:
    """Find what a path leads to, and when each connection became known."""
    reached = {thing: 0}
    unseen: dict[str, Unseen] = {}

    for position, hop in enumerate(path):
        following: dict[str, int] = {}

        for near, since in reached.items():
            ends = [
                LinkEnd(BY_ID, near, 0),
                *reader.names_of(hop.near, near),
            ]

            for end in ends:
                for far in reader.far_ends(hop, end.by, end.value):
                    known = max(since, end.time_ms, far.time_ms)
                    found = (
                        [(far.value, 0)]
                        if far.by == BY_ID
                        else list(
                            reader.things_named(hop.far, far.by, far.value)
                        )
                    )

                    for name, named_at in found:
                        time_ms = max(known, named_at)
                        following[name] = min(
                            following.get(name, time_ms), time_ms
                        )

                    if far.by == BY_ID:
                        continue

                    key = f"{position}:{far.by}:{far.value}"
                    until = min(
                        (max(known, at) for _, at in found), default=None
                    )
                    earlier = unseen.get(key)

                    if earlier is not None:
                        known = min(known, earlier.since_ms)
                        until = min(
                            (
                                item
                                for item in (until, earlier.until_ms)
                                if item is not None
                            ),
                            default=None,
                        )

                    unseen[key] = Unseen(key, known, until)

        reached = following

    return reached, list(unseen.values())


def starts_of(reader: LinkReader, thing: str, path: Path) -> set[str]:
    """Walk a path backwards to find the things whose rules it affects."""
    backwards = tuple(hop.reversed() for hop in reversed(path))
    return set(follow(reader, thing, backwards)[0])
