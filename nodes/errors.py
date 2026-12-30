class NodeError(Exception):
    """A read that failed.

    ``code`` is safe to log. ``hint`` helps whoever wrote the definition and
    may quote their own code, so it is returned to them and never logged.
    """

    def __init__(self, code: str, hint: str = "") -> None:
        self.code = code
        self.hint = hint
        super().__init__(code)


class TooMuch(NodeError):
    """There was too much to read at once. A shorter span may work."""
