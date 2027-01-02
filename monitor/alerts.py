import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from engine.records import Finding
from engine.store import Happening, Store
from engine.trace import read_trace
from observations.files import install_bytes
from readers.times import iso

FILENAME = "alerts.json"
POSITION = "alerted_through"
INTERVAL_SECONDS = 3600
PAGE = 1000
MAX_LINES = 10
MAX_EXAMPLES = 3
MAX_TEXT = 300
# Amazon SNS allows 256 KiB.
MAX_BYTES = 100_000

type Publish = Callable[[str, str], None]


def plain(text: str) -> str:
    """Records can hold anything, so keep only what an email can show."""
    text = "".join(item if item.isprintable() else " " for item in text)
    return text if len(text) <= MAX_TEXT else text[: MAX_TEXT - 3] + "..."


def describe_step(step: Happening) -> str:
    at = iso(step.time_ms)[11:19]
    values = ", ".join(
        f"{key}: {'missing' if value is None else value}"
        for key, value in step.kept.items()
    )
    return plain(f"      {at}  {step.event}" + (f"  {values}" * bool(values)))


@dataclass(frozen=True)
class News:
    """A finding, and the store that knows what led to it."""

    store: Store
    finding: Finding


@dataclass
class Group:
    """The same rule, broken or fixed, for any number of things."""

    word: str
    rule: str
    news: list[News] = field(default_factory=list)

    def describe(self, traced: set[tuple[str, str, str]]) -> list[str]:
        """Show the newest first. They matter most.

        One broken file can break many rules, so its steps are shown once.
        """
        newest = sorted(
            self.news, key=lambda item: item.finding.at_ms, reverse=True
        )
        count = len(newest)
        times = "" if count == 1 else f" ({count:,} times)"
        lines = [f"  {self.word}  {self.rule}{times}"]

        for item in newest[:MAX_EXAMPLES]:
            finding = item.finding
            at = iso(finding.at_ms)[:16].replace("T", " ")
            label = plain(finding.label)
            lines.append(f"    {at} UTC  {label}: {plain(finding.message)}")
            kind = finding.details["thing_kind"]

            if (finding.pipeline, kind, finding.thing) in traced:
                lines.append("      (steps are above)")
                continue

            traced.add((finding.pipeline, kind, finding.thing))
            trace = read_trace(item.store, finding)
            lines.extend(describe_step(step) for step in trace.steps)

            if not trace.complete:
                lines.append("      (some steps are left out)")

        if count > MAX_EXAMPLES:
            lines.append(f"    and {count - MAX_EXAMPLES:,} more")

        return lines


def read_news(store: Store) -> tuple[int, list[News]]:
    """Return what an email should say, and the position after it.

    Only the newest conclusion for each thing and rule matters. A recovery is
    news only if the problem was bad enough for an email.
    """
    position = int(store.state(POSITION) or 0)
    latest: dict[tuple[str, str, str], News] = {}

    while page := store.findings(position, PAGE):
        for sequence, item in page:
            position = sequence
            key = (item.pipeline, item.rule, item.thing)

            if item.level == "bad" or (
                item.recovered and store.was_bad(item, sequence)
            ):
                latest[key] = News(store, item)

    return position, list(latest.values())


def compose(news: list[News]) -> tuple[str, str]:
    """Write one short email that groups equal problems."""
    pipelines: dict[str, dict[tuple[str, str], Group]] = {}

    for item in news:
        rule = item.finding.rule
        word = "BAD" if item.finding.level == "bad" else "FIXED"
        groups = pipelines.setdefault(item.finding.pipeline, {})
        group = groups.setdefault((word, rule), Group(word, rule))
        group.news.append(item)

    traced: set[tuple[str, str, str]] = set()
    problems = 0
    lines = []

    for pipeline, groups in sorted(pipelines.items()):
        ordered = sorted(
            groups.values(),
            key=lambda group: (group.word, -len(group.news)),
        )
        problems += sum(group.word == "BAD" for group in ordered)
        lines.append(pipeline)

        for group in ordered[:MAX_LINES]:
            lines.extend(group.describe(traced))

        if len(ordered) > MAX_LINES:
            lines.append(f"  and {len(ordered) - MAX_LINES} more rules")

        lines.append("")

    what = (
        f"{problems} problem{'' if problems == 1 else 's'}"
        if problems
        else "recovered"
    )
    where = (
        next(iter(pipelines))
        if len(pipelines) == 1
        else f"{len(pipelines)} pipelines"
    )
    body = "\n".join(lines).encode()[:MAX_BYTES].decode(errors="ignore")
    return (
        f"Data Pipeline Monitor: {what} in {where}"[:100],
        f"{body}\nYou get at most one of these emails an hour.",
    )


def last_sent(path: Path) -> int:
    return json.loads(path.read_text())["sent_at"] if path.exists() else 0


def send(
    stores: Mapping[str, Store], directory: Path, publish: Publish, now: int
) -> int:
    """Email new problems and recoveries, at most once an hour.

    The position is saved after sending, so a crash can repeat an email but
    never lose one.
    """
    path = directory / FILENAME

    if now - last_sent(path) < INTERVAL_SECONDS:
        return 0

    read = {name: read_news(store) for name, store in stores.items()}
    news = [item for _, found in read.values() for item in found]

    if news:
        publish(*compose(news))
        install_bytes(path, json.dumps({"sent_at": now}).encode(), 0o640)

    for name, (position, _) in read.items():
        store = stores[name]

        if str(position) != (store.state(POSITION) or "0"):
            with store.transaction():
                store.set_state(POSITION, str(position))

    return len(news)
