import argparse
import json
import logging
from pathlib import Path
from typing import Any

from collector.definition import plan, resolve_sources, validate
from collector.registered import CONNECTORS
from legacy_monitor.log_rules.definition import flatten
from legacy_monitor.log_rules.matching import Matcher
from legacy_monitor.pipeline_health.collection import with_collection
from legacy_monitor.pipeline_health.definition import bind, parse
from observations.configuration import InvalidConfiguration
from observations.console import configure_logging
from observations.files import install_bytes
from observations.models import Source
from observations.subscriptions import manifest
from observations.yaml import dump_yaml, load_yaml

from .configurations import (
    COLLECTION_FILENAME,
    LOG_RULES_FILENAME,
    PIPELINE_HEALTH_FILENAME,
    YAML_FILENAME,
)
from .definition import compile_definition

LOGGER = logging.getLogger(__name__)
TEMPLATES = Path(__file__).parent / "templates"


def check_rules(
    definition: dict[str, Any], sources: dict[str, Source]
) -> None:
    rules = flatten(definition)

    for identifier, rule in rules.items():
        if sources[rule["log"]].connector != "cloudwatch_logs":
            raise InvalidConfiguration(
                f"{identifier}: problems need a CloudWatch log"
            )

    with Matcher(rules):
        pass


def configure(
    root: Path,
    templates: Path,
    approved: dict[str, Any],
    destination: Path,
    replacement: Path | None = None,
) -> dict[str, Any]:
    """Validate the whole YAML file before installing anything from it."""
    installed = root / YAML_FILENAME
    from_template = replacement is None and not installed.exists()
    source = replacement or (
        templates / YAML_FILENAME if from_template else installed
    )
    payload = source.read_bytes()
    definition = load_yaml(source)
    compiled = compile_definition(definition)
    catalog = validate(
        compiled.catalog, approved, resolve_template=from_template
    )

    if from_template:
        logs = {
            identifier: {**log, **catalog["sources"][identifier]}
            for identifier, log in definition.get("logs", {}).items()
        }
        payload = dump_yaml({**definition, "logs": logs})

    sources = resolve_sources(catalog, CONNECTORS.configure(approved))
    collection = plan(
        sources,
        (manifest(compiled.log_rules), manifest(compiled.pipeline_health)),
    )
    check_rules(compiled.log_rules, sources)
    health = parse(compiled.pipeline_health)
    bind(health, with_collection(approved, health, collection))

    if installed != source:
        install_bytes(installed, payload)

    for filename, value in (
        (COLLECTION_FILENAME, collection),
        (LOG_RULES_FILENAME, compiled.log_rules),
        (PIPELINE_HEALTH_FILENAME, compiled.pipeline_health),
    ):
        install_bytes(destination / filename, json.dumps(value).encode())

    return collection


def main() -> None:
    configure_logging()
    parser = argparse.ArgumentParser()
    parser.add_argument("--approved", type=Path, required=True)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--templates", type=Path, default=TEMPLATES)
    parser.add_argument("--destination", type=Path, required=True)
    parser.add_argument("--pipelines", type=Path)
    args = parser.parse_args()
    configure(
        args.root,
        args.templates,
        json.loads(args.approved.read_text()),
        args.destination,
        args.pipelines,
    )
    LOGGER.info("Pipelines and shared collection plan validated.")


if __name__ == "__main__":
    main()
