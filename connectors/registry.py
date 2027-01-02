from .aws import Aws
from .base import Connector
from .snowflake import Snowflake
from .sqlite import Sqlite
from .websites import Websites

# Adding a connector takes one class and one line here.
CONNECTORS: dict[str, type[Connector]] = {
    item.kind: item for item in (Aws, Snowflake, Sqlite, Websites)
}
