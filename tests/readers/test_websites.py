import http.client
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import patch

from collector.execution import Deadline
from connectors.errors import ReadError, TooMuch
from connectors.websites import Websites, websites
from observations.configuration import InvalidConfiguration


class Pages(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.path == "/moved":
            self.answer(302, location="https://two.example.com/page?a=1")
        elif self.path == "/away":
            self.answer(302, location="https://elsewhere.com/")
        elif self.path == "/loop":
            self.answer(302, location="/loop")
        elif self.path == "/missing":
            self.answer(404)
        elif self.path == "/short":
            self.answer(200, length=100)
        else:
            self.answer(200)

    def answer(self, status: int, location: str = "", length: int = 0) -> None:
        body = f"{self.headers['Host'].split(':')[0]} {self.path}".encode()
        self.send_response(status)

        if location:
            self.send_header("Location", location)

        self.send_header("Content-Length", str(length or len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_: object) -> None:
        pass


class WebsiteTests(unittest.TestCase):
    def setUp(self) -> None:
        server = HTTPServer(("127.0.0.1", 0), Pages)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.asked: list[str] = []

        def connect(host: str, timeout: float) -> http.client.HTTPConnection:
            self.asked.append(host)
            return http.client.HTTPConnection(
                "127.0.0.1", server.server_port, timeout=timeout
            )

        self.websites = Websites(
            {"websites": ("example.com", "two.example.com")}, connect
        )

    def read(self, url: str) -> str:
        return self.websites.read(url, Deadline(10))

    def test_reads_a_page_and_follows_an_approved_redirect(self) -> None:
        self.assertIn("/a?b=c", self.read("https://example.com/a?b=c"))
        self.assertIn("/page?a=1", self.read("https://example.com/moved"))
        self.assertEqual(self.asked[-1], "two.example.com")

    def test_only_approved_addresses_are_read(self) -> None:
        for url in (
            "http://example.com/",
            "https://example.com:8443/",
            "https://www.example.com/",
            "https://example.com.evil.com/",
            "https://example.com@evil.com/",
            "https://me@example.com/",
            "https://169.254.169.254/",
            "file:///etc/passwd",
            "https://[",
            "",
        ):
            with self.subTest(url=url), self.assertRaises(ReadError) as found:
                self.read(url)

            self.assertEqual(found.exception.code, "refused")

        self.assertEqual(self.asked, [])

        with self.assertRaises(ReadError) as found:
            self.read("https://example.com/away")

        self.assertEqual(found.exception.code, "refused")
        self.assertEqual(self.asked, ["example.com"])

    def test_part_of_a_page_or_an_error_is_never_a_page(self) -> None:
        for path, message in (
            ("loop", "Too many redirects"),
            ("missing", "answered 404"),
            ("short", "cut short"),
            ("a b", "could not be read"),
        ):
            with (
                self.subTest(path=path),
                self.assertRaises(ReadError) as found,
            ):
                self.read(f"https://example.com/{path}")

            self.assertIn(message, found.exception.hint)

        with (
            patch("connectors.websites.MAX_PAGE_BYTES", 5),
            self.assertRaises(TooMuch),
        ):
            self.read("https://example.com/")

    def test_a_website_is_a_name(self) -> None:
        for name in ("https://example.com", "10.0.0.1", "localhost", "*.com"):
            with (
                self.subTest(name=name),
                self.assertRaisesRegex(InvalidConfiguration, "as example.com"),
            ):
                websites([name])


if __name__ == "__main__":
    unittest.main()
