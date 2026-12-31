from .base import Reader
from .command import Command
from .files import S3Files
from .logs import CloudWatchLogs
from .python_code import PythonCode
from .schedule import Schedule
from .sql import Sql

# Adding a reader takes one class and one line here.
READERS: dict[str, type[Reader]] = {
    item.name: item
    for item in (
        CloudWatchLogs,
        S3Files,
        Schedule,
        Sql,
        Command,
        PythonCode,
    )
}
