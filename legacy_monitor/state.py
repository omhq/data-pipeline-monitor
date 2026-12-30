from pathlib import Path

from observations import store

from . import pool

DIRECTORY = Path("/var/lib/hermes-lab-observations")
CHECKS_FILENAME = "checks.sqlite3"
DATABASES = (store.FILENAME, pool.FILENAME, CHECKS_FILENAME)
LOCK_FILES = (".poll.lock", ".log-rules.lock", ".pipeline-health.lock")
