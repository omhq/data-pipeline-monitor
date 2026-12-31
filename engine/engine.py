import hashlib
import json
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from typing import Any

from .definition import Definition, Pipeline, Rule, RuleSet, ThingName
from .graph import Path, follow, starts_of
from .judge import Conclusion, Judgement, judge
from .matching import literal
from .records import Batch, Finding, Level, Record, as_name
from .rules import ITSELF, OWN, Change
from .store import Happening, Store

MAX_NAME_LENGTH = 1024
MAX_VALUE_LENGTH = 4096
LOOKS_PER_RULE = 1000


@dataclass
class Intake:
    """What became of a batch of records."""

    new: int = 0
    repeated: int = 0
    unmatched: int = 0
    # Older than its source had promised. Conclusions may be corrected.
    late: int = 0
    # Records that matched, but did not name the thing they are about. A
    # number here means that the YAML and the records disagree.
    unnamed: Counter[str] = field(default_factory=Counter)


@dataclass(frozen=True)
class Touched:
    """A thing to look at again. No event means its connections changed."""

    pipeline: str
    kind: str
    thing: str
    event: str | None = None


class Engine:
    """Turn records into a graph of things, and judge it by the rules.

    Records go in through ``take`` and conclusions come out of ``check``.
    The engine never reads a clock or a source. The same records, in any
    order and any number of batches, end in the same conclusions.
    """

    def __init__(self, definition: Definition, store: Store) -> None:
        self.definition = definition
        self.store = store

        with store.transaction():
            store.use_definition(
                definition.revision,
                (
                    (pipeline.name, rule)
                    for pipeline in definition.pipelines.values()
                    for rule in pipeline.rules
                ),
            )

    # Records in

    def take(self, batch: Batch) -> Intake:
        if batch.source not in self.definition.sources:
            raise ValueError(f"Source {batch.source} is not defined")

        intake = Intake()
        touched: set[Touched] = set()

        with self.store.transaction():
            promised = self.store.progress().get(batch.source, -1)

            for record in batch.records:
                self.take_record(batch.source, record, intake, touched)
                intake.late += record.time_ms <= promised

            for item in touched:
                self.look_again(item)

            if batch.complete_through_ms is not None:
                self.store.move_progress(
                    batch.source, batch.complete_through_ms
                )

        return intake

    def take_record(
        self,
        source: str,
        record: Record,
        intake: Intake,
        touched: set[Touched],
    ) -> None:
        matched = False
        found: set[Touched] = set()

        for pipeline in self.definition.pipelines.values():
            for event in pipeline.events.values():
                if event.source != source or not event.when.matches(
                    record.fields
                ):
                    continue

                matched = True
                kept = {
                    key: readable(value)
                    for key, value in event.values(record.fields).items()
                }
                happening = Happening(
                    event.name, source, record.identifier, record.time_ms, kept
                )

                for name in event.things:
                    thing = self.read_name(name, record)

                    if thing is None:
                        intake.unnamed[f"{pipeline.name}.{event.name}"] += 1
                        continue

                    if self.store.add_happening(
                        pipeline.name, name.kind, thing, happening
                    ):
                        found.add(
                            Touched(
                                pipeline.name, name.kind, thing, event.name
                            )
                        )

                    found |= self.take_names(
                        pipeline, name.kind, thing, happening
                    )

            for link in pipeline.links.values():
                if link.source != source or not link.when.matches(
                    record.fields
                ):
                    continue

                matched = True
                start = self.read_name(link.start, record)
                end = self.read_name(link.end, record)

                if start is None or end is None:
                    intake.unnamed[f"{pipeline.name}.{link.name}"] += 1
                    continue

                if self.store.add_link(
                    pipeline.name,
                    link.name,
                    (link.start.by, start),
                    (link.end.by, end),
                    record.time_ms,
                ):
                    found |= self.linked(pipeline, link.start, start)
                    found |= self.linked(pipeline, link.end, end)

        if not matched:
            intake.unmatched += 1
        elif found:
            intake.new += 1
        else:
            intake.repeated += 1

        touched |= found

    def read_name(self, name: ThingName, record: Record) -> str | None:
        value = name.read(record.fields)

        if value is None or len(value) > MAX_NAME_LENGTH:
            return None

        return value

    def take_names(
        self, pipeline: Pipeline, kind: str, thing: str, happening: Happening
    ) -> set[Touched]:
        """Remember the values that a link may use to find this thing."""
        found = set()

        for key, value in happening.kept.items():
            other_name = as_name(value)

            if (kind, key) not in pipeline.lookups or other_name is None:
                continue

            if self.store.add_name(
                pipeline.name,
                kind,
                thing,
                (key, other_name),
                happening.time_ms,
            ):
                found.add(Touched(pipeline.name, kind, thing))

        return found

    def linked(
        self, pipeline: Pipeline, end: ThingName, value: str
    ) -> set[Touched]:
        links = self.store.links(pipeline.name)
        return {
            Touched(pipeline.name, end.kind, thing)
            for thing, _ in links.things_named(end.kind, end.by, value)
        }

    def look_again(self, item: Touched) -> None:
        """Mark every thing whose rules could be affected by this one."""
        links = self.store.links(item.pipeline)

        for rule in self.definition.pipelines[item.pipeline].rules.values():
            starts: set[str] = set()

            if item.kind == rule.kind and (
                item.event is None or item.event in rule.own_events
            ):
                starts.add(item.thing)

            for path, events in rule.paths.items():
                for steps, hop in enumerate(path, 1):
                    at_end = steps == len(path) and item.event in events

                    if hop.far == item.kind and (item.event is None or at_end):
                        starts |= starts_of(links, item.thing, path[:steps])

            for thing in starts:
                self.store.look_at(item.pipeline, rule.name, thing)

    # Conclusions out

    def check(self, looks_per_rule: int = LOOKS_PER_RULE) -> list[Finding]:
        """Judge everything that can be judged with what is known so far."""
        findings = []

        with self.store.transaction():
            progress = self.store.progress()

            for pipeline in self.definition.pipelines.values():
                for rule in pipeline.rules.values():
                    if not rule.sources <= progress.keys():
                        continue

                    known_until = min(progress[item] for item in rule.sources)

                    for thing in self.store.due(
                        pipeline.name, rule.name, known_until, looks_per_rule
                    ):
                        findings.extend(
                            self.look(pipeline, rule, thing, known_until)
                        )

        return findings

    def look(
        self, pipeline: Pipeline, rules: RuleSet, thing: str, known_until: int
    ) -> list[Finding]:
        happenings = self.store.happenings(
            pipeline.name, rules.kind, thing, rules.own_events
        )
        settled = [item for item in happenings if item.time_ms <= known_until]
        rule = choose(rules, settled)
        start = (
            next(
                (item for item in happenings if item.event == rule.after), None
            )
            if rule is not None
            else None
        )
        judgement = Judgement()

        if rule is not None and start is not None:
            if start.time_ms < self.store.forgotten_before():
                self.store.looked_at(pipeline.name, rules.name, thing)
                return []

            judgement = judge(
                rule.condition,
                start.time_ms,
                rule.within_ms,
                self.changes(pipeline, rule, thing, happenings),
                known_until,
            )

        later = [item.time_ms for item in happenings[len(settled) :]]

        if judgement.look_again_at_ms is not None:
            later.append(judgement.look_again_at_ms)

        if later:
            self.store.look_at(pipeline.name, rules.name, thing, min(later))
        else:
            self.store.looked_at(pipeline.name, rules.name, thing)

        # A thing that was forgotten and then mentioned again has no start.
        if start is None and not settled:
            return []

        return self.conclude(
            pipeline,
            rules,
            thing,
            [
                self.finding(pipeline, rule, thing, start.time_ms, item)
                for item in judgement.conclusions
            ]
            if rule is not None and start is not None
            else [],
        )

    def changes(
        self,
        pipeline: Pipeline,
        rule: Rule,
        thing: str,
        happenings: Iterable[Happening],
    ) -> list[Change]:
        found = [
            change(item, OWN, ITSELF)
            for item in happenings
            if item.event in rule.condition.own_events
        ]
        paths: dict[Path, frozenset[str]] = {}

        for measure in rule.condition.measures:
            paths[measure.path] = (
                paths.get(measure.path, frozenset()) | measure.events
            )

        links = self.store.links(pipeline.name)

        for path, events in paths.items():
            members, unseen = follow(links, thing, path)

            for member, since in members.items():
                found.append(
                    Change(since, (since, "", ""), path, f"thing:{member}")
                )

                if not events:
                    continue

                found.extend(
                    change(item, path, f"thing:{member}", since)
                    for item in self.store.happenings(
                        pipeline.name, path[-1].far, member, events
                    )
                )

            for item in unseen:
                if item.until_ms == item.since_ms:
                    continue

                member = f"unseen:{item.key}"
                found.append(
                    Change(
                        item.since_ms, (item.since_ms, "", ""), path, member
                    )
                )

                if item.until_ms is not None:
                    found.append(
                        Change(
                            item.until_ms,
                            (item.until_ms, "", ""),
                            path,
                            member,
                            present=False,
                        )
                    )

        return found

    def finding(
        self,
        pipeline: Pipeline,
        rule: Rule,
        thing: str,
        start_ms: int,
        conclusion: Conclusion,
    ) -> Finding:
        levels: dict[str, Level] = {
            "ok": "good",
            "problem": rule.level,
            "unclear": "warning",
        }
        message = conclusion.message
        at_deadline = conclusion.at_ms == start_ms + rule.within_ms

        if conclusion.outcome != "ok" and rule.within_ms and at_deadline:
            message += f" within {length(rule.within_ms)} of {rule.after}"

        return Finding(
            digest(
                pipeline.name,
                rule.name,
                rule.kind,
                thing,
                conclusion.at_ms,
                conclusion.outcome,
                message,
            ),
            pipeline.name,
            rule.name,
            conclusion.outcome,
            thing,
            self.label(pipeline, rule.kind, thing),
            conclusion.at_ms,
            levels[conclusion.outcome],
            message,
            conclusion.recovered,
            {"thing_kind": rule.kind, "after": rule.after, "start": start_ms},
        )

    def label(self, pipeline: Pipeline, kind: str, thing: str) -> str:
        label = pipeline.labels[kind]

        if label is None:
            return thing

        events = [
            event.name
            for event in pipeline.events.values()
            if kind in event.kinds and label in event.keep
        ]
        values = [
            as_name(item.kept.get(label))
            for item in self.store.happenings(
                pipeline.name, kind, thing, events
            )
        ]
        return next((value for value in values if value is not None), thing)

    def conclude(
        self,
        pipeline: Pipeline,
        rules: RuleSet,
        thing: str,
        conclusions: list[Finding],
    ) -> list[Finding]:
        """Save what is new, and take back what no longer holds.

        A record can arrive after its source promised that it was complete.
        The conclusions then change, and the reader is told.
        """
        standing = self.store.current(pipeline.name, rules.name, thing)
        wanted = {item.identifier: item for item in conclusions}
        withdrawn = {
            base: entry
            for base, entry in standing.items()
            if base not in wanted
        }
        added = [item for base, item in wanted.items() if base not in standing]

        for sequence, _ in withdrawn.values():
            self.store.withdraw(sequence)

        before = next(
            (finding for _, finding in reversed(standing.values())), None
        )
        now_fine = not conclusions or conclusions[-1].level == "good"
        taken_back = (
            bool(withdrawn)
            and before is not None
            and before.level != "good"
            and now_fine
        )

        if taken_back and added and added[-1] is conclusions[-1]:
            added[-1] = replace(added[-1], recovered=True)
            taken_back = False

        saved = [self.save(item, standing=True) for item in added]

        if taken_back and before is not None:
            saved.append(
                self.save(
                    replace(
                        before,
                        identifier=digest("corrected", before.identifier),
                        kind="corrected",
                        level="good",
                        message=f"no longer true: {before.message}",
                        recovered=True,
                    ),
                    standing=False,
                )
            )

        return saved

    def save(self, finding: Finding, *, standing: bool) -> Finding:
        base = finding.identifier
        repeats = self.store.repeats(base)

        if repeats:
            finding = replace(finding, identifier=f"{base}-{repeats}")

        self.store.add_finding(base, finding, standing=standing)
        return finding

    # Housekeeping

    @property
    def longest_wait_ms(self) -> int:
        return max(
            rule.within_ms
            for pipeline in self.definition.pipelines.values()
            for rules in pipeline.rules.values()
            for rule in rules.variants
        )

    def forget(self, keep_ms: int) -> None:
        """Drop things older than this, measured by the slowest source."""
        if keep_ms <= self.longest_wait_ms:
            raise ValueError("Keep things for longer than the longest within")

        with self.store.transaction():
            progress = self.store.progress()

            if self.definition.sources.keys() <= progress.keys():
                slowest = min(progress[key] for key in self.definition.sources)
                before = max(slowest - keep_ms, self.store.forgotten_before())
                self.store.forget(before)


def readable(value: Any) -> Any:
    """Keep single values only. Anything else counts as unreadable."""
    if not literal(value):
        return None
    if type(value) is str and len(value) > MAX_VALUE_LENGTH:
        return None

    return value


def choose(rules: RuleSet, happenings: Iterable[Happening]) -> Rule | None:
    """Use the first group that matches, or the rule without a group."""
    values: dict[str, Mapping[str, Any]] = {
        item.event: item.kept for item in happenings
    }
    return next(
        (
            rule
            for rule in rules.variants
            if rule.group is None or rule.group.matches(values)
        ),
        None,
    )


def change(
    item: Happening, path: Path, member: str, since_ms: int = 0
) -> Change:
    return Change(
        max(item.time_ms, since_ms),
        (item.time_ms, item.source, item.record),
        path,
        member,
        item.event,
        item.kept,
    )


def length(milliseconds: int) -> str:
    seconds = milliseconds // 1000

    for size, unit in ((3600, "hour"), (60, "minute"), (1, "second")):
        if seconds % size == 0:
            count = seconds // size
            return f"{count} {unit}" + ("" if count == 1 else "s")

    return f"{seconds} seconds"


def digest(*parts: str | int) -> str:
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()
