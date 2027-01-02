import io
import unittest
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import Mock, patch

from botocore.exceptions import ClientError, EndpointConnectionError
from botocore.response import StreamingBody

from aws_access.credentials import Credentials
from collector.execution import CollectionError, Deadline
from connectors.aws_session import AwsSession, aws_time
from connectors.errors import ReadError
from readers.parallel import in_parallel


def credentials(minutes: float | None, key: str = "a") -> Credentials:
    end = (
        None
        if minutes is None
        else datetime.now(UTC) + timedelta(minutes=minutes)
    )
    return Credentials(key, "secret", "token", end)


class AwsSessionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.sign_in = Mock(return_value=credentials(60))
        self.session = AwsSession("us-east-1", self.sign_in)
        self.aws = Mock()
        create = patch.object(
            self.session.library, "create_client", return_value=self.aws
        )
        self.create = create.start()
        self.addCleanup(create.stop)

    def ask(self) -> dict[str, Any]:
        return self.session.request("logs", "find", {"a": 1}, Deadline(5))

    def test_one_sign_in_and_one_client_serve_every_call(self) -> None:
        self.aws.find.return_value = {"events": [], "ResponseMetadata": {}}
        self.assertEqual(self.ask(), {"events": []})
        self.ask()
        self.aws.find.assert_called_with(a=1)
        self.sign_in.assert_called_once()
        self.create.assert_called_once()

    def test_credentials_are_renewed_before_they_end(self) -> None:
        self.aws.find.return_value = {}
        self.sign_in.return_value = credentials(1)
        self.ask()
        self.ask()
        # The same ones came back, so it does not ask again right away.
        self.sign_in.assert_called_once()
        self.session.next_renewal = 0
        self.sign_in.return_value = credentials(60, "b")
        self.ask()
        self.ask()
        self.assertEqual(self.sign_in.call_count, 2)
        self.assertEqual(
            self.create.call_args.kwargs["aws_access_key_id"], "b"
        )

    def test_a_failed_renewal_keeps_what_still_works(self) -> None:
        self.aws.find.return_value = {}
        self.sign_in.return_value = credentials(1)
        self.ask()
        self.session.next_renewal = 0
        self.sign_in.side_effect = CollectionError("aws_failure")
        self.ask()
        self.session.credentials = credentials(-1)
        self.session.next_renewal = 0

        with self.assertRaisesRegex(ReadError, "aws_failure"):
            self.ask()

    def test_failures_become_codes_without_what_aws_said(self) -> None:
        for given, code in (
            ("AccessDeniedException", "access_denied"),
            ("NoSuchKey", "not_found"),
            ("ThrottlingException", "throttled"),
            ("Other", "aws_failure"),
        ):
            self.aws.find.side_effect = ClientError(
                {"Error": {"Code": given, "Message": "private"}}, "find"
            )

            with self.assertRaises(ReadError) as caught:
                self.ask()

            self.assertEqual(caught.exception.code, code)
            self.assertNotIn("private", str(caught.exception))

        self.aws.find.side_effect = EndpointConnectionError(endpoint_url="x")

        with self.assertRaisesRegex(ReadError, "aws_failure"):
            self.ask()

    def test_an_expired_sign_in_is_replaced_on_the_next_call(self) -> None:
        self.aws.find.side_effect = [
            ClientError({"Error": {"Code": "ExpiredToken"}}, "find"),
            {"ok": True},
        ]

        with self.assertRaisesRegex(ReadError, "credentials_expired"):
            self.ask()

        self.assertEqual(self.ask(), {"ok": True})
        self.assertEqual(self.sign_in.call_count, 2)

    def test_a_file_is_only_read_if_it_is_still_the_same(self) -> None:
        body = StreamingBody(io.BytesIO(b"[1]"), 3)
        self.aws.get_object.return_value = {"Body": body}
        found = self.session.read_file("b", "k", '"tag"', Deadline(5))
        self.assertEqual(found, b"[1]")
        self.aws.get_object.assert_called_once_with(
            Bucket="b", Key="k", IfMatch='"tag"'
        )

    def test_a_late_call_is_not_made(self) -> None:
        self.aws.find.return_value = {}
        self.ask()
        self.aws.find.reset_mock()

        with self.assertRaisesRegex(ReadError, "execution_timeout"):
            self.session.request("logs", "find", {}, Deadline(-1))

        self.aws.find.assert_not_called()

    def test_every_time_that_aws_writes_is_read(self) -> None:
        wanted = datetime(2027, 1, 1, 14, 15, 28, tzinfo=UTC)

        for value in (
            "2027-01-01T14:15:28.000Z",
            "Fri, 01 Jan 2027 14:15:28 GMT",
            wanted.timestamp(),
        ):
            self.assertEqual(aws_time(value), wanted)


class ParallelTests(unittest.TestCase):
    def test_results_keep_their_order_and_large_items_wait(self) -> None:
        busy: list[int] = []
        most = 0

        def work(item: int) -> int:
            nonlocal most
            busy.append(item)
            most = max(most, sum(busy))
            busy.remove(item)
            return item * 2

        items = [5, 1, 9, 30, 2] * 20
        found = list(in_parallel(work, items, 8, lambda item: item, 10))
        self.assertEqual(found, [item * 2 for item in items])
        self.assertLessEqual(most, 30)

    def test_the_first_failure_stops_the_rest(self) -> None:
        started: list[int] = []

        def work(item: int) -> int:
            started.append(item)
            raise ReadError("aws_failure")

        with self.assertRaises(ReadError):
            list(in_parallel(work, range(10_000), 2))

        self.assertLess(len(started), 10_000)


if __name__ == "__main__":
    unittest.main()
