from collections.abc import Mapping
from typing import Any

from observations.configuration import InvalidConfiguration, within

from .base import Node
from .code import PythonCode
from .connections import Aws, Code, Connection, Connections
from .databases import Snowflake, Sqlite
from .files import S3Files
from .logs import CloudWatchLogs
from .schedule import Schedule
from .sql import Sql

# Adding a kind of node or connection takes one class and one line here.
NODES: dict[str, type[Node]] = {
    item.name: item
    for item in (CloudWatchLogs, S3Files, Schedule, Sql, PythonCode)
}
CONNECTIONS: dict[str, type[Connection]] = {
    item.kind: item for item in (Aws, Snowflake, Sqlite, Code)
}


def create_nodes(
    sources: Mapping[str, Mapping[str, Any]], connections: Connections
) -> dict[str, Node]:
    """Build the node behind every source in a definition."""
    nodes = {}

    for identifier, value in sources.items():
        with within(f"sources.{identifier}"):
            if value["node"] not in NODES:
                raise InvalidConfiguration(
                    f"node is one of {', '.join(NODES)}"
                )

            node = NODES[value["node"]]
            connection = None

            if node.connection_type is not None:
                connection = connections.get(
                    value.get("connection"), node.connection_type
                )
            elif "connection" in value:
                raise InvalidConfiguration(f"{node.name} needs no connection")

            nodes[identifier] = node.create(value, connection)

    return nodes
