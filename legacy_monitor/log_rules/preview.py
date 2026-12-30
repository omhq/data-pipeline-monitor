import argparse
from collections.abc import Sequence
from pathlib import Path

from legacy_monitor.definition import compile_definition
from observations.console import write_json
from observations.yaml import load_yaml

from .definition import flatten
from .matching import MAX_BLOCK_BYTES, Matcher


def main(arguments: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="try-rule", description="Test your problems on some log text."
    )
    parser.add_argument("--definition", type=Path, required=True)
    parser.add_argument("--log", required=True)
    parser.add_argument("--text", type=Path, required=True)

    args = parser.parse_args(arguments)
    compiled = compile_definition(load_yaml(args.definition))
    rules = {
        identifier: rule
        for identifier, rule in flatten(compiled.log_rules).items()
        if rule["log"] == args.log
    }

    if not rules:
        parser.error("no enabled pipeline lists problems for this log")

    with args.text.open("rb") as stream:
        body = stream.read(MAX_BLOCK_BYTES + 1)

    if len(body) > MAX_BLOCK_BYTES:
        parser.error("text block exceeds 256 KiB")

    text = body.decode("utf-8")

    with Matcher(rules) as matcher:
        matches = matcher.match([text])[0]

    write_json(
        {
            identifier: {
                "severity": rules[identifier]["severity"],
                "spans": spans,
            }
            for identifier, spans in matches.items()
        }
    )


if __name__ == "__main__":
    main()
