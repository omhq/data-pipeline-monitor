from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from observations.configuration import (
    InvalidConfiguration,
    duration,
    fields,
    fingerprint,
    name,
    within,
)

from .graph import BY_ID, Hop, Path
from .matching import Match, literal, parse_match
from .records import Level, as_number, combined_name, find_field
from .rules import (
    Compare,
    Comparison,
    Condition,
    EventValue,
    Expect,
    ExpectEvery,
    Expression,
    Fixed,
    Having,
    Measured,
    Members,
    Never,
    Total,
)

VERSION = 1
MAX_PIPELINES = 64
MAX_RULES = 64
MAX_HOPS = 4
MAX_WITHIN_SECONDS = 31 * 86400
LEVELS: tuple[Level, ...] = ("warning", "bad")
PARTS = ("things", "events", "links", "rules", "groups")
COMPARISONS = (
    "equals",
    "not_equals",
    "more_than",
    "less_than",
    "at_least",
    "at_most",
)


@dataclass(frozen=True)
class ThingName:
    """Where a record names a thing, by its ID or by a value it is known by."""

    kind: str
    by: str
    paths: tuple[str, ...]

    def read(self, record: Mapping[str, Any]) -> str | None:
        return combined_name([find_field(record, path) for path in self.paths])


@dataclass(frozen=True)
class EventRule:
    name: str
    source: str
    when: Match
    things: tuple[ThingName, ...]
    keep: Mapping[str, str]

    @property
    def kinds(self) -> frozenset[str]:
        return frozenset(thing.kind for thing in self.things)

    def values(self, record: Mapping[str, Any]) -> dict[str, Any]:
        return {
            key: find_field(record, path) for key, path in self.keep.items()
        }


@dataclass(frozen=True)
class LinkRule:
    name: str
    reverse: str
    source: str
    when: Match
    start: ThingName
    end: ThingName


@dataclass(frozen=True)
class Rule:
    name: str
    kind: str
    after: str
    within_ms: int
    level: Level
    condition: Condition
    group: Match | None = None

    @property
    def group_events(self) -> frozenset[str]:
        """Events named by the group, as in ``landed.path``."""
        paths = self.group.paths() if self.group else set()
        return frozenset(path.partition(".")[0] for path in paths)

    @property
    def own_events(self) -> frozenset[str]:
        return self.condition.own_events | self.group_events | {self.after}


@dataclass(frozen=True)
class RuleSet:
    """One named rule, with the groups that replace it for some things."""

    name: str
    kind: str
    variants: tuple[Rule, ...]
    sources: frozenset[str]

    @property
    def own_events(self) -> frozenset[str]:
        return frozenset(
            event for rule in self.variants for event in rule.own_events
        )

    @property
    def paths(self) -> dict[Path, frozenset[str]]:
        """Every path the rule follows, and the events it reads at its end."""
        found: dict[Path, frozenset[str]] = {}

        for rule in self.variants:
            for measure in rule.condition.measures:
                found[measure.path] = (
                    found.get(measure.path, frozenset()) | measure.events
                )

        return found


@dataclass(frozen=True)
class Pipeline:
    name: str
    labels: Mapping[str, str | None]
    events: Mapping[str, EventRule]
    links: Mapping[str, LinkRule]
    rules: Mapping[str, RuleSet]
    lookups: frozenset[tuple[str, str]]


@dataclass(frozen=True)
class Definition:
    sources: Mapping[str, Mapping[str, Any]]
    pipelines: Mapping[str, Pipeline]
    revision: str


def mapping(value: object, what: str) -> dict[str, Any]:
    if type(value) is not dict:
        raise InvalidConfiguration(f"{what} needs named entries")

    for key in value:
        name(key)

    return value


def known(value: object, choices: Mapping[str, object], what: str) -> str:
    if type(value) is not str or value not in choices:
        defined = ", ".join(sorted(choices)) or "none"
        raise InvalidConfiguration(
            f"{what} {value} is not defined. Defined: {defined}"
        )

    return value


def names(value: object, choices: Mapping[str, object], what: str) -> Any:
    listed = value if type(value) is list else [value]

    if not listed:
        raise InvalidConfiguration(f"Name at least one {what}")

    return tuple(known(item, choices, what) for item in listed)


def field_path(value: object) -> str:
    if type(value) is not str or not 1 <= len(value) <= 256:
        raise InvalidConfiguration("Use the name of a field in the record")

    return value


def field_paths(value: object) -> tuple[str, ...]:
    listed = value if type(value) is list else [value]

    if not 1 <= len(listed) <= 8:
        raise InvalidConfiguration("Use one to eight field names")

    return tuple(field_path(item) for item in listed)


class PipelineParser:
    """Read one pipeline and check that all its parts fit together."""

    def __init__(
        self,
        identifier: str,
        parts: Mapping[str, dict[str, Any]],
        sources: Mapping[str, str],
    ) -> None:
        self.identifier = identifier
        self.parts = parts
        self.sources = sources
        self.labels: dict[str, str | None] = {}
        self.events: dict[str, EventRule] = {}
        self.links: dict[str, LinkRule] = {}
        self.directions: dict[str, tuple[LinkRule, bool]] = {}

    def parse(self) -> Pipeline:
        for kind, value in self.parts["things"].items():
            with within(f"things.{kind}"):
                settings = fields(value, set(), {"label"})
                self.labels[kind] = (
                    name(settings["label"]) if "label" in settings else None
                )

        for identifier, value in self.parts["events"].items():
            with within(f"events.{identifier}"):
                self.events[identifier] = self.event(identifier, value)

        self.check_labels()

        for identifier, value in self.parts["links"].items():
            with within(f"links.{identifier}"):
                self.link(identifier, value)

        rules = self.rules()

        if not rules:
            raise InvalidConfiguration("Add at least one rule")

        return Pipeline(
            self.identifier,
            self.labels,
            self.events,
            self.links,
            rules,
            frozenset(
                (end.kind, end.by)
                for link in self.links.values()
                for end in (link.start, link.end)
                if end.by != BY_ID
            ),
        )

    def check_labels(self) -> None:
        for kind, label in self.labels.items():
            if label is not None:
                self.keepers(kind, label)

    def keepers(self, kind: str, value: str) -> list[EventRule]:
        """Find the events that say this value about this kind of thing."""
        found = [
            event
            for event in self.events.values()
            if kind in event.kinds and value in event.keep
        ]

        if not found:
            raise InvalidConfiguration(f"No event keeps {value} for {kind}")

        return found

    def source(self, value: object) -> str:
        return self.sources[known(value, self.sources, "Source")]

    def event(self, identifier: str, value: object) -> EventRule:
        raw = fields(value, {"source", "thing"}, {"when", "keep"})
        things = raw["thing"]

        if type(things) is not dict or not things:
            raise InvalidConfiguration("thing needs a kind and a field")

        keep = mapping(raw.get("keep", {}), "keep")
        return EventRule(
            identifier,
            self.source(raw["source"]),
            parse_match(raw["when"]) if "when" in raw else Match(),
            tuple(
                ThingName(
                    known(kind, self.labels, "Thing"), BY_ID, field_paths(path)
                )
                for kind, path in things.items()
            ),
            {key: field_path(path) for key, path in keep.items()},
        )

    def link_end(self, value: object) -> ThingName:
        if type(value) is not dict or len(value) != 1:
            raise InvalidConfiguration("Name one kind of thing at each end")

        kind, path = next(iter(value.items()))
        known(kind, self.labels, "Thing")

        if type(path) is not dict:
            return ThingName(kind, BY_ID, field_paths(path))
        if len(path) != 1:
            raise InvalidConfiguration("Look a thing up by one kept value")

        by, field = next(iter(path.items()))
        self.keepers(kind, by)
        return ThingName(kind, by, field_paths(field))

    def link(self, identifier: str, value: object) -> None:
        raw = fields(value, {"source", "from", "to", "reverse"}, {"when"})
        link = LinkRule(
            identifier,
            name(raw["reverse"]),
            self.source(raw["source"]),
            parse_match(raw["when"]) if "when" in raw else Match(),
            self.link_end(raw["from"]),
            self.link_end(raw["to"]),
        )

        for direction, forward in ((identifier, True), (link.reverse, False)):
            if direction in self.directions:
                raise InvalidConfiguration(
                    f"The link name {direction} is used twice"
                )

            self.directions[direction] = (link, forward)

        self.links[identifier] = link

    def path(self, value: object, kind: str) -> tuple[Path, str]:
        """Resolve link names into hops, starting at one kind of thing."""
        listed = names(value, self.directions, "Link")

        if len(listed) > MAX_HOPS:
            raise InvalidConfiguration(f"Follow at most {MAX_HOPS} links")

        hops = []

        for step in listed:
            link, forward = self.directions[step]
            near, far = (
                (link.start, link.end) if forward else (link.end, link.start)
            )

            if near.kind != kind:
                raise InvalidConfiguration(
                    f"{step} starts at {near.kind}, not at {kind}"
                )

            hops.append(Hop(link.name, forward, near.kind, far.kind))
            kind = far.kind

        return tuple(hops), kind

    def happens_to(self, event: str, kind: str) -> str:
        if kind not in self.events[event].kinds:
            raise InvalidConfiguration(f"{event} does not happen to {kind}")

        return event

    def value_of(self, text: object, kind: str) -> tuple[str, str]:
        """Read ``event.value`` and check that the event keeps it."""
        event, _, value = (
            text.partition(".") if type(text) is str else ("", "", "")
        )

        if not event or not value:
            raise InvalidConfiguration("Write a value as event.value")

        self.happens_to(known(event, self.events, "Event"), kind)

        if value not in self.events[event].keep:
            raise InvalidConfiguration(f"{event} does not keep {value}")

        return event, value

    def expression(self, value: object, kind: str) -> Expression:
        if type(value) is str:
            return EventValue(*self.value_of(value, kind))
        if type(value) is not dict:
            raise InvalidConfiguration(
                "A value is event.value, or a count or sum over links"
            )
        if "count" in value:
            raw = fields(value, {"count"}, {"with"})
            path, far = self.path(raw["count"], kind)
            text = " ".join(names(raw["count"], self.directions, "Link"))

            if "with" not in raw:
                return Measured(Members(path), f"number of {text}")

            events = names(raw["with"], self.events, "Event")

            for event in events:
                self.happens_to(event, far)

            return Measured(
                Having(path, events),
                f"number of {text} {' or '.join(events)}",
            )
        if "sum" in value:
            raw = fields(value, {"sum", "over"})
            path, far = self.path(raw["over"], kind)
            event, kept = self.value_of(raw["sum"], far)
            text = " ".join(names(raw["over"], self.directions, "Link"))
            return Measured(
                Total(path, event, kept), f"total {event} {kept} over {text}"
            )

        raw = fields(value, {"value"})
        return EventValue(*self.value_of(raw["value"], kind))

    def kind_of(self, raw: dict[str, Any], event: str) -> str:
        kinds = self.events[event].kinds

        if "on" in raw:
            kind = known(raw["on"], self.labels, "Thing")
            self.happens_to(event, kind)
            return kind
        if len(kinds) > 1:
            raise InvalidConfiguration(
                f"{event} happens to {', '.join(sorted(kinds))}. "
                "Add on to choose one"
            )

        return next(iter(kinds))

    def expect(self, raw: dict[str, Any]) -> tuple[str, str, Condition]:
        fields(raw, {"expect", "after", "within"}, {*SHARED, "every"})
        after = known(raw["after"], self.events, "Event")
        kind = self.kind_of(raw, after)
        events = names(raw["expect"], self.events, "Event")

        if "every" not in raw:
            for event in events:
                self.happens_to(event, kind)

            return kind, after, Expect(events)

        path, far = self.path(raw["every"], kind)

        for event in events:
            self.happens_to(event, far)

        text = " ".join(names(raw["every"], self.directions, "Link"))
        return kind, after, ExpectEvery(path, text, events)

    def never(self, raw: dict[str, Any]) -> tuple[str, str, Condition]:
        fields(raw, {"never"}, {*SHARED, "cleared_by"})
        event = known(raw["never"], self.events, "Event")
        kind = self.kind_of(raw, event)
        cleared_by = (
            names(raw["cleared_by"], self.events, "Event")
            if "cleared_by" in raw
            else ()
        )

        for other in cleared_by:
            self.happens_to(other, kind)

        if event in cleared_by:
            raise InvalidConfiguration(f"{event} cannot clear itself")

        return kind, event, Never(event, cleared_by)

    def compare(self, raw: dict[str, Any]) -> tuple[str, str, Condition]:
        fields(raw, {"value"}, {*SHARED, "after", "within", *COMPARISONS})

        if "after" in raw:
            after = known(raw["after"], self.events, "Event")
        elif type(raw["value"]) is str:
            after = known(raw["value"].partition(".")[0], self.events, "Event")
        else:
            raise InvalidConfiguration("A count or sum needs after")

        kind = self.kind_of(raw, after)
        comparisons = []

        for operation in COMPARISONS:
            if operation not in raw:
                continue

            operand = raw[operation]
            expected: Expression

            if type(operand) is dict:
                expected = self.expression(operand, kind)
            elif not literal(operand) or (
                operation not in ("equals", "not_equals")
                and as_number(operand) is None
            ):
                raise InvalidConfiguration(f"{operation} needs a number")
            else:
                expected = Fixed(operand)

            comparisons.append(Comparison(operation, expected))

        if not comparisons:
            raise InvalidConfiguration(
                "Compare the value using one of " + ", ".join(COMPARISONS)
            )

        return (
            kind,
            after,
            Compare(self.expression(raw["value"], kind), tuple(comparisons)),
        )

    def rule(
        self, identifier: str, value: object, group: Match | None
    ) -> Rule:
        if type(value) is not dict:
            raise InvalidConfiguration("A rule needs named settings")

        kinds = [key for key in RULE_PARSERS if key in value]

        if len(kinds) != 1:
            raise InvalidConfiguration(
                "A rule needs one of " + ", ".join(RULE_PARSERS)
            )

        kind, after, condition = RULE_PARSERS[kinds[0]](self, value)
        level = value.get("otherwise", "bad")

        if level not in LEVELS:
            raise InvalidConfiguration("otherwise is warning or bad")

        seconds = (
            duration(value["within"], 0, MAX_WITHIN_SECONDS)
            if "within" in value
            else 0
        )
        rule = Rule(
            identifier, kind, after, seconds * 1000, level, condition, group
        )

        if group is not None:
            for path in group.paths():
                self.value_of(path, kind)

        return rule

    def rules(self) -> dict[str, RuleSet]:
        variants: dict[str, list[Rule]] = {}

        for group, value in self.parts["groups"].items():
            with within(f"groups.{group}"):
                raw = fields(value, {"match", "rules"})
                match = parse_match(raw["match"])

                for identifier, rule in mapping(raw["rules"], "rules").items():
                    with within(identifier):
                        variants.setdefault(identifier, []).append(
                            self.rule(identifier, rule, match)
                        )

        for identifier, value in self.parts["rules"].items():
            with within(f"rules.{identifier}"):
                variants.setdefault(identifier, []).append(
                    self.rule(identifier, value, None)
                )

        if len(variants) > MAX_RULES:
            raise InvalidConfiguration(f"Define at most {MAX_RULES} rules")

        return {
            identifier: self.rule_set(identifier, rules)
            for identifier, rules in variants.items()
        }

    def rule_set(self, identifier: str, rules: list[Rule]) -> RuleSet:
        kinds = {rule.kind for rule in rules}

        if len(kinds) > 1:
            raise InvalidConfiguration(
                f"rules.{identifier}: a group must check the same kind of "
                "thing as the rule it replaces"
            )

        found = RuleSet(identifier, kinds.pop(), tuple(rules), frozenset())
        events = set(found.own_events)
        links = set()

        for path, at_end in found.paths.items():
            events |= at_end

            for hop in path:
                link = self.links[hop.link]
                links.add(link)

                for end in (link.start, link.end):
                    if end.by != BY_ID:
                        events |= {
                            event.name
                            for event in self.keepers(end.kind, end.by)
                        }

        sources = {self.events[event].source for event in events} | {
            link.source for link in links
        }
        return RuleSet(
            identifier, found.kind, found.variants, frozenset(sources)
        )


SHARED = frozenset({"on", "otherwise"})
RULE_PARSERS: dict[
    str,
    Callable[[PipelineParser, dict[str, Any]], tuple[str, str, Condition]],
] = {
    "expect": PipelineParser.expect,
    "never": PipelineParser.never,
    "value": PipelineParser.compare,
}


def merge(
    profile: dict[str, Any], pipeline: dict[str, Any]
) -> dict[str, dict[str, Any]]:
    """Add a pipeline's own parts to its profile. ``false`` removes one."""
    parts = {}

    for part in PARTS:
        base = mapping(profile.get(part, {}), part)
        changes = mapping(pipeline.get(part, {}), part)

        for key, value in changes.items():
            if value is False and key not in base:
                raise InvalidConfiguration(
                    f"{part}.{key} is not in the profile, so it can't be "
                    "removed"
                )

        parts[part] = {
            key: value
            for key, value in {**base, **changes}.items()
            if value is not False
        }

    return parts


def parse_pipeline(
    identifier: str,
    value: object,
    sources: Mapping[str, object],
    profiles: Mapping[str, dict[str, Any]],
) -> Pipeline:
    raw = fields(value, set(), {"profile", "sources", *PARTS})
    profile = (
        profiles[known(raw["profile"], profiles, "Profile")]
        if "profile" in raw
        else {}
    )
    renamed = {
        alias: known(source, sources, "Source")
        for alias, source in mapping(raw.get("sources", {}), "sources").items()
    }
    parser = PipelineParser(
        identifier,
        merge(profile, raw),
        {**{source: source for source in sources}, **renamed},
    )
    return parser.parse()


def parse(value: object) -> Definition:
    """Check a whole definition. Anything unclear is refused, not guessed."""
    raw = fields(value, {"version", "sources", "pipelines"}, {"profiles"})

    if type(raw["version"]) is not int or raw["version"] != VERSION:
        raise InvalidConfiguration(f"Use version: {VERSION}")

    sources = mapping(raw["sources"], "sources")
    profiles = mapping(raw.get("profiles", {}), "profiles")
    pipelines = mapping(raw["pipelines"], "pipelines")

    if not 1 <= len(pipelines) <= MAX_PIPELINES:
        raise InvalidConfiguration(f"Define one to {MAX_PIPELINES} pipelines")

    for identifier, source in sources.items():
        with within(f"sources.{identifier}"):
            if (
                type(source) is not dict
                or type(source.get("connector")) is not str
            ):
                raise InvalidConfiguration("A source needs a connector")

    for identifier, profile in profiles.items():
        with within(f"profiles.{identifier}"):
            fields(profile, set(), set(PARTS))

    parsed = {}

    for identifier, pipeline in pipelines.items():
        with within(identifier):
            parsed[identifier] = parse_pipeline(
                identifier, pipeline, sources, profiles
            )

    return Definition(sources, parsed, fingerprint(raw))
