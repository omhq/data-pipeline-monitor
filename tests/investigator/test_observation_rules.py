import tempfile
import unittest
from pathlib import Path
from typing import Any

from legacy_monitor.definition import compile_definition
from legacy_monitor.log_rules.definition import flatten, validate
from legacy_monitor.log_rules.matching import Matcher, MatchError
from observations.configuration import InvalidConfiguration
from observations.yaml import load_yaml

TEMPLATE = (
    Path(__file__).resolve().parents[2]
    / "legacy_monitor/templates/pipelines.yaml"
)


def definition() -> dict[str, Any]:
    """Compile the installed template with one problem of our own."""
    value = compile_definition(load_yaml(TEMPLATE)).log_rules
    value["consumer"]["subscriptions"]["processor_logs"][
        "initial_lookback"
    ] = "2m"
    value["pipelines"]["synthetic_loader"]["problems"] = {
        "connection_failure": {
            "log": "processor_logs",
            "severity": "error",
            "match": {
                "all": [{"contains": "JDBC"}, {"regex": r"(?i)timed out"}]
            },
        }
    }
    return value


class DefinitionTests(unittest.TestCase):
    def test_yaml_rejects_duplicate_keys_aliases_and_python_tags(self) -> None:
        for payload in (
            "version: 1\nversion: 1\n",
            "sources: &s {}\nextra: *s\n",
            "!!python/object/apply:os.system ['echo unsafe']",
            "sources: [",
            "sources: " + "[" * 20 + "0" + "]" * 20,
        ):
            with tempfile.TemporaryDirectory() as directory:
                source = Path(directory) / "definition.yaml"
                source.write_text(payload)

                with self.assertRaises(InvalidConfiguration):
                    load_yaml(source)

    def test_rules_must_name_subscribed_sources(self) -> None:
        value = definition()
        pipeline = value["pipelines"]["synthetic_loader"]
        pipeline["problems"]["connection_failure"]["log"] = "unsubscribed"

        with self.assertRaises(InvalidConfiguration):
            validate(value)

    def test_investigation_instructions_are_bounded_and_strict(self) -> None:
        for instructions in (None, [], "", " \n", "x" * 8001, "界" * 6000):
            value = definition()
            value["pipelines"]["synthetic_loader"]["investigation"][
                "instructions"
            ] = instructions

            with self.assertRaises(InvalidConfiguration):
                validate(value)

    def test_rules_work_without_investigation_context(self) -> None:
        value = definition()
        del value["pipelines"]["synthetic_loader"]["investigation"]
        self.assertEqual(validate(value), value)


class MatcherTests(unittest.TestCase):
    def test_messy_multiline_text_and_literal_metacharacters(self) -> None:
        rules = flatten(definition())
        rules["connection_failure"] = rules.pop(
            "synthetic_loader.connection_failure"
        )
        rules["literal"] = {
            "severity": "warning",
            "match": {"contains": "retry[2].*"},
        }

        rules["alternative"] = {
            "severity": "critical",
            "match": {
                "any": [{"contains": "refused"}, {"regex": "(?i)pool full"}]
            },
        }

        text = "opening JDBC\nretry[2].*\n  Caused by: Read TIMED OUT"

        with Matcher(rules) as matcher:
            first, second, third = matcher.match(
                [text, "everything completed", "POOL FULL"]
            )

        self.assertEqual(set(first), {"connection_failure", "literal"})
        self.assertEqual(second, {})
        self.assertEqual(set(third), {"alternative"})

        spans = first["connection_failure"]

        self.assertEqual(
            [text[start:end] for start, end in spans],
            [
                "JDBC",
                "TIMED OUT",
            ],
        )

    def test_invalid_expressions_fail_in_worker(self) -> None:
        for expression in ({"regex": "["}, {"unsupported": "text"}):
            with self.subTest(expression=expression):
                with self.assertRaises(MatchError):
                    with Matcher({"bad": {"match": expression}}):
                        pass

    def test_reads_require_an_active_worker(self) -> None:
        matcher = Matcher({"literal": {"match": {"contains": "error"}}})

        with self.assertRaisesRegex(MatchError, "not running"):
            matcher.receive()
        with self.assertRaisesRegex(MatchError, "not running"):
            matcher.match(["error"])

        with matcher:
            self.assertEqual(matcher.match(["ok"]), [{}])

        with self.assertRaisesRegex(MatchError, "not running"):
            matcher.receive()
        with self.assertRaisesRegex(MatchError, "not running"):
            matcher.match(["error"])

    def test_pathological_pattern_is_killed_instead_of_hanging(self) -> None:
        matcher = Matcher({"bad": {"match": {"regex": "^(a+)+$"}}})

        with matcher:
            matcher.timeout = 0.1

            with self.assertRaisesRegex(MatchError, "timed out"):
                matcher.match(["a" * 10000 + "!"])

        process = matcher.process

        if process is None:
            self.fail("Matcher did not create a worker")

        self.assertFalse(process.is_alive())

    def test_oversized_block_is_unknown_instead_of_a_nonmatch(self) -> None:
        rules = flatten(definition())

        with Matcher(rules) as matcher:
            with self.assertRaisesRegex(MatchError, "byte limit"):
                matcher.match(["x" * (256 * 1024 + 1)])


if __name__ == "__main__":
    unittest.main()
