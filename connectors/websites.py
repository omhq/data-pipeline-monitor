import http.client
import re
from collections.abc import Callable, Mapping
from typing import Any
from urllib.parse import urljoin, urlsplit

from collector.execution import CollectionError, Deadline
from observations.configuration import InvalidConfiguration
from observations.settings import Setting, texts

from .base import Connector
from .errors import ReadError, TooMuch

MAX_PAGE_BYTES = 16 * 1024 * 1024
MAX_REDIRECTS = 3
CONNECT_SECONDS = 20
HOST = re.compile(
    r"(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]*[a-z]"
)
REDIRECTS = (301, 302, 303, 307, 308)

type Connect = Callable[[str, float], http.client.HTTPConnection]


def connect(host: str, timeout: float) -> http.client.HTTPConnection:
    return http.client.HTTPSConnection(host, timeout=timeout)


def websites(value: object) -> tuple[str, ...]:
    listed = texts(value)

    for item in listed:
        # A name only, so never an address inside the network.
        if not HOST.fullmatch(item):
            raise InvalidConfiguration(
                f"Write a website as example.com, not {item}"
            )

    return listed


class Websites(Connector):
    """Public pages that a person has approved for free code to read.

    The code never opens a connection. It asks for an address, and this reads
    the page if it is allowed.
    """

    kind = "websites"
    settings = (
        Setting(
            "websites",
            "Websites that Python may read, without a sign-in.",
            websites,
            ["status.example.com"],
        ),
    )
    methods = ("web",)

    def __init__(
        self, settings: Mapping[str, Any], connect: Connect = connect
    ) -> None:
        super().__init__(settings)
        self.allowed: tuple[str, ...] = settings["websites"]
        self.connect = connect

    def allows(self) -> dict[str, Any]:
        return {"websites": list(self.allowed)}

    def ask(
        self, method: str, arguments: list[Any], deadline: Deadline
    ) -> Any:
        if method != "web":
            return super().ask(method, arguments, deadline)

        [url] = arguments
        return self.read(url, deadline)

    def read(self, url: object, deadline: Deadline) -> str:
        """Return the text of one page, following approved redirects."""
        for _ in range(MAX_REDIRECTS + 1):
            host, path = self.check(url)
            status, location, body = self.fetch(host, path, deadline)

            if status == 200:
                return body.decode(errors="replace")
            if status not in REDIRECTS or not location:
                raise ReadError("web_failed", f"{host} answered {status}")

            url = urljoin(f"https://{host}{path}", location)

        raise ReadError("web_failed", "Too many redirects")

    def check(self, url: object) -> tuple[str, str]:
        """Split an address into its host and path, if it is approved."""
        try:
            parts = urlsplit(url if type(url) is str else "")
            port = parts.port
        except ValueError:
            raise ReadError("refused", "This is not a web address") from None

        host = parts.hostname or ""

        if parts.scheme != "https" or port not in (None, 443):
            raise ReadError("refused", "Use an address that starts https://")
        if parts.username is not None or host not in self.allowed:
            raise ReadError(
                "refused",
                f"Approved websites: {', '.join(self.allowed) or 'none'}",
            )

        path = parts.path or "/"
        return host, f"{path}?{parts.query}" if parts.query else path

    def fetch(
        self, host: str, path: str, deadline: Deadline
    ) -> tuple[int, str | None, bytes]:
        connection = self.connect(
            host, min(deadline.remaining(), CONNECT_SECONDS)
        )

        try:
            connection.request(
                "GET", path, headers={"User-Agent": "data-pipeline-monitor/1"}
            )
            response: Any = connection.getresponse()
            body = bytearray()

            while response.status == 200:
                deadline.remaining()
                part = response.read1(65536)

                if not part:
                    break

                body += part

                if len(body) > MAX_PAGE_BYTES:
                    raise TooMuch("response_too_large")

            if response.status == 200 and response.length:
                raise ReadError("web_failed", "The page was cut short")

            return response.status, response.getheader("Location"), bytes(body)
        except CollectionError, ReadError:
            raise
        except OSError, http.client.HTTPException, ValueError:
            raise ReadError(
                "web_unavailable", f"{host} could not be read"
            ) from None
        finally:
            connection.close()
