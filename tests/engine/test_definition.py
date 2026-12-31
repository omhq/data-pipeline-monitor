import copy
import tempfile
import unittest
from pathlib import Path
from typing import Any

import engine
from engine.definition import parse
from observations.configuration import InvalidConfiguration
from observations.yaml import load_yaml

from .support import PIPELINES, Run, said


def raw(name: str) -> dict[str, Any]:
    return load_yaml(PIPELINES / f"{name}.yaml")


class DefinitionTests(unittest.TestCase):
    def test_mistakes_are_refused_with_the_place_and_the_reason(self) -> None:
        cases = (
            (
                ("rules", "summary_not_empty", "value"),
                "summarized.order",
                "summarized does not keep order",
            ),
            (
                ("rules", "every_shipment_delivered", "expect"),
                "arrived",
                "Event arrived is not defined",
            ),
            (
                ("rules", "every_shipment_delivered", "every"),
                "ships",
                "ships starts at shipment, not at order",
            ),
            (
                ("rules", "every_shipment_delivered", "expect"),
                "placed",
                "placed does not happen to shipment",
            ),
            (("rules", "report_total", "equal"), 1, "Unknown settings: equal"),
            (
                ("rules", "report_total", "otherwise"),
                "good",
                "otherwise is warning or bad",
            ),
            (
                ("events", "placed", "source"),
                "topic",
                "Source topic is not defined",
            ),
            (
                ("links", "ships_in", "from"),
                {"order": {"code": "order_id"}},
                "No event keeps code for order",
            ),
            (("links", "counted_in", "reverse"), "ships", "is used twice"),
            (
                ("events", "placed", "when"),
                {"type": {"like": "x"}},
                "not like",
            ),
        )

        for path, value, message in cases:
            with self.subTest(path=path):
                definition = raw("orders")
                target = definition["pipelines"]["orders"]

                for key in path[:-1]:
                    target = target[key]

                target[path[-1]] = value

                with self.assertRaises(InvalidConfiguration) as caught:
                    parse(definition)

                self.assertIn(message, str(caught.exception))
                self.assertIn(path[1], str(caught.exception))

    def test_a_pipeline_can_change_or_remove_parts_of_its_profile(
        self,
    ) -> None:
        definition = raw("files")
        pipeline = definition["pipelines"]["file_loader"]
        second = copy.deepcopy(pipeline)
        second["sources"] = {"worker": "uploads"}
        second["rules"] = {
            "has_rows": False,
            "reached_the_end": {
                "after": "landed",
                "expect": "loaded",
                "within": "5m",
            },
        }
        definition["pipelines"]["second"] = second
        pipelines = parse(definition).pipelines
        self.assertIn("has_rows", pipelines["file_loader"].rules)
        self.assertNotIn("has_rows", pipelines["second"].rules)
        base = pipelines["second"].rules["reached_the_end"].variants[-1]
        self.assertEqual(base.within_ms, 300_000)
        self.assertEqual(
            pipelines["second"].events["loaded"].source, "uploads"
        )

    def test_edit_applies_to_open_work_and_repeats_nothing(self) -> None:
        run = Run(self, parse(raw("files")))
        upload = {"object": {"version-id": "old", "key": "incoming/a"}}
        run.tell(said("uploads", 0, detail=upload))
        self.assertEqual(len(run.read_until(30)), 1)
        upload = {"object": {"version-id": "new", "key": "incoming/b"}}
        run.tell(said("uploads", 30, detail=upload))
        run.read_until(31)

        changed = raw("files")
        rules = changed["profiles"]["file_load"]["rules"]
        rules["reached_the_end"]["within"] = "5m"
        definition = parse(changed)
        run.engine = type(run.engine)(definition, run.store)
        self.assertEqual(run.read_until(34), [])
        self.assertEqual([item.thing for item in run.read_until(35)], ["new"])

    def test_the_example_in_the_guide_works(self) -> None:
        guide = Path(engine.__path__[0]).parent / "docs" / "ENGINE.md"
        example = guide.read_text().split("```yaml\n")[1].split("```")[0]

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "example.yaml"
            path.write_text(example)
            definition = parse(load_yaml(path))

        self.assertEqual(len(definition.pipelines["file_loader"].rules), 2)

    def test_the_core_names_no_product_or_pipeline(self) -> None:
        words = ("snowflake", "s3", "aws", "zip", "autoloader", "cloudwatch")

        for path in Path(engine.__path__[0]).glob("*.py"):
            text = path.read_text().lower()

            for word in words:
                self.assertNotIn(word, text, path.name)


if __name__ == "__main__":
    unittest.main()
