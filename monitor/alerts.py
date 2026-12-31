import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from engine.records import Finding
from engine.store import Store
from observations.files import install_bytes
from readers.times import iso

FILENAME = "alerts.json"
POSITION = "alerted_through"
INTERVAL_SECONDS = 3600
PAGE = 1000
MAX_LINES = 10
MAX_EXAMPLES = 3
MAX_TEXT = 300
# Linux allows 128 KiB for one argument of a command.
MAX_BYTES = 100_000

type Publish = Callable[[str, str], None]


def plain(text: str) -> str:
    """Records can hold anything, so keep only what an email can show."""
    text = "".join(item if item.isprintable() else " " for item in text)
    return text if len(text) <= MAX_TEXT else text[: MAX_TEXT - 3] + "..."


@dataclass
class Group:
    """The same rule, broken or fixed, for any number of things."""

    word: str
    rule: str
    findings: list[Finding] = field(default_factory=list)

    def describe(self) -> list[str]:
        """Show the newest first. They matter most."""
        newest = sorted(
            self.findings, key=lambda item: item.at_ms, reverse=True
        )
        count = len(newest)
        times = "" if count == 1 else f" ({count:,} times)"
        lines = [f"  {self.word}  {self.rule}{times}"]

        for item in newest[:MAX_EXAMPLES]:
            at = iso(item.at_ms)[:16].replace("T", " ")
            label = plain(item.label)
            lines.append(f"    {at} UTC  {label}: {plain(item.message)}")

        if count > MAX_EXAMPLES:
            lines.append(f"    and {count - MAX_EXAMPLES:,} more")

        return lines


def read_news(store: Store) -> tuple[int, list[Finding]]:
    """Return what an email should say, and the position after it.

    Only the newest conclusion for each thing and rule matters. A recovery is
    news only if the problem was bad enough for an email.
    """
    position = int(store.state(POSITION) or 0)
    latest: dict[tuple[str, str, str], Finding] = {}

    while page := store.findings(position, PAGE):
        for sequence, item in page:
            position = sequence
            key = (item.pipeline, item.rule, item.thing)

            if item.level == "bad" or (
                item.recovered and store.was_bad(item, sequence)
            ):
                latest[key] = item

    return position, list(latest.values())


def compose(findings: list[Finding]) -> tuple[str, str]:
    """Write one short email that groups equal problems."""
    pipelines: dict[str, dict[tuple[str, str], Group]] = {}

    for item in findings:
        word = "BAD" if item.level == "bad" else "FIXED"
        groups = pipelines.setdefault(item.pipeline, {})
        group = groups.setdefault((word, item.rule), Group(word, item.rule))
        group.findings.append(item)

    problems = 0
    lines = []

    for pipeline, groups in sorted(pipelines.items()):
        ordered = sorted(
            groups.values(),
            key=lambda group: (group.word, -len(group.findings)),
        )
        problems += sum(group.word == "BAD" for group in ordered)
        lines.append(pipeline)

        for group in ordered[:MAX_LINES]:
            lines.extend(group.describe())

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

    news = {name: read_news(store) for name, store in stores.items()}
    findings = [item for _, found in news.values() for item in found]

    if findings:
        publish(*compose(findings))
        install_bytes(path, json.dumps({"sent_at": now}).encode(), 0o640)

    for name, (position, _) in news.items():
        store = stores[name]

        if str(position) != (store.state(POSITION) or "0"):
            with store.transaction():
                store.set_state(POSITION, str(position))

    return len(findings)
