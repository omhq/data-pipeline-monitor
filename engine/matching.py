from collections.abc import Callable, Mapping
from dataclasses import dataclass
from fractions import Fraction
from typing import Any

from observations.configuration import InvalidConfiguration

from .records import as_number, find_field

type Test = Callable[[object, object], bool]


def same(value: object, expected: object) -> bool:
    """Compare without letting true equal 1."""
    if type(value) is bool or type(expected) is bool:
        return value is expected

    return value == expected


def text_test(test: Callable[[str, str], bool]) -> Test:
    def run(value: object, expected: object) -> bool:
        return (
            type(value) is str
            and type(expected) is str
            and test(value, expected)
        )

    return run


def number_test(test: Callable[[Fraction, Fraction], bool]) -> Test:
    def run(value: object, expected: object) -> bool:
        left = as_number(value)
        right = as_number(expected)
        return left is not None and right is not None and test(left, right)

    return run


TEXT_TESTS = {
    "starts_with": text_test(str.startswith),
    "ends_with": text_test(str.endswith),
    "contains": text_test(str.__contains__),
}
NUMBER_TESTS = {
    "more_than": number_test(Fraction.__gt__),
    "less_than": number_test(Fraction.__lt__),
    "at_least": number_test(Fraction.__ge__),
    "at_most": number_test(Fraction.__le__),
}
TESTS: dict[str, Test] = {
    "is": same,
    "is_not": lambda value, expected: not same(value, expected),
    "exists": lambda value, expected: (value is not None) is expected,
    **TEXT_TESTS,
    **NUMBER_TESTS,
}


@dataclass(frozen=True)
class FieldTest:
    path: str
    name: str
    expected: object

    def matches(self, fields: Mapping[str, Any]) -> bool:
        return TESTS[self.name](find_field(fields, self.path), self.expected)


@dataclass(frozen=True)
class Match:
    """Every test must pass, and at least one choice in each ``any`` list."""

    tests: tuple[FieldTest, ...] = ()
    choices: tuple[tuple[Match, ...], ...] = ()

    def matches(self, fields: Mapping[str, Any]) -> bool:
        return all(test.matches(fields) for test in self.tests) and all(
            any(choice.matches(fields) for choice in group)
            for group in self.choices
        )

    def paths(self) -> set[str]:
        return {test.path for test in self.tests} | {
            path
            for group in self.choices
            for choice in group
            for path in choice.paths()
        }


def literal(value: object) -> bool:
    return type(value) in (str, int, float, bool)


def parse_test(path: str, name: object, expected: object) -> FieldTest:
    if type(name) is not str or name not in TESTS:
        raise InvalidConfiguration(
            f"{path}: use one of {', '.join(TESTS)}, not {name}"
        )
    if name == "exists" and type(expected) is not bool:
        raise InvalidConfiguration(f"{path}: exists needs true or false")
    if name in TEXT_TESTS and type(expected) is not str:
        raise InvalidConfiguration(f"{path}: {name} needs text")
    if name in NUMBER_TESTS and as_number(expected) is None:
        raise InvalidConfiguration(f"{path}: {name} needs a number")
    if not literal(expected):
        raise InvalidConfiguration(f"{path}: {name} needs a single value")

    return FieldTest(path, name, expected)


def parse_match(value: object) -> Match:
    """Read ``field: value``, ``field: [values]``, or ``field: {test: x}``."""
    if type(value) is not dict or not value:
        raise InvalidConfiguration("when needs at least one field to compare")

    tests: list[FieldTest] = []
    choices: list[tuple[Match, ...]] = []

    for path, expected in value.items():
        if path == "any":
            if type(expected) is not list or not expected:
                raise InvalidConfiguration("any needs a list of choices")

            choices.append(tuple(parse_match(item) for item in expected))
        elif type(expected) is dict and expected:
            tests.extend(
                parse_test(path, name, operand)
                for name, operand in expected.items()
            )
        elif type(expected) is list and expected:
            choices.append(
                tuple(
                    Match((parse_test(path, "is", item),)) for item in expected
                )
            )
        else:
            tests.append(parse_test(path, "is", expected))

    return Match(tuple(tests), tuple(choices))
