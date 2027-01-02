import time
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from threading import Lock
from typing import Any

from botocore.config import Config
from botocore.exceptions import (
    BotoCoreError,
    ClientError,
    ParamValidationError,
)
from botocore.session import Session
from botocore.utils import parse_timestamp

from aws_access.configuration import CredentialError
from aws_access.credentials import Credentials
from aws_access.provider import CredentialProvider
from collector.execution import CollectionError, Deadline
from collector.providers.aws.identity import AwsIdentity
from collector.providers.aws.process import run_json

from .errors import ReadError

CONNECTIONS = 16
CHUNK_BYTES = 1024 * 1024
RENEW_BEFORE = timedelta(minutes=2)
RENEW_EVERY_SECONDS = 30
# The start of an AWS error code, and what we call it.
ERRORS = (
    ("AccessDenied", "access_denied"),
    ("NoSuchKey", "not_found"),
    ("NoSuchBucket", "not_found"),
    ("ResourceNotFound", "not_found"),
    ("InvalidObjectState", "archived"),
    ("ExpiredToken", "credentials_expired"),
    ("Throttling", "throttled"),
    ("SlowDown", "throttled"),
)

type SignIn = Callable[[Deadline], Credentials]


def aws_time(value: Any) -> datetime:
    """Read a time. The library's own way takes most of a listing's time."""
    try:
        return datetime.fromisoformat(value)
    except TypeError, ValueError:
        return parse_timestamp(value)


def sign_in_with(identity: AwsIdentity) -> SignIn:
    """Sign in with the AWS CLI, which checks that it is the right account."""
    provider = CredentialProvider(identity.authentication)

    def sign_in(deadline: Deadline) -> Credentials:
        def call(
            command: list[str], environment: dict[str, str]
        ) -> dict[str, Any]:
            return run_json(command, environment, deadline)

        try:
            return provider.authenticate(call).credentials
        except CredentialError as error:
            raise CollectionError(error.code) from None

    return sign_in


class AwsSession:
    """Signed-in connections to AWS that are kept open and shared.

    Starting the AWS CLI costs about half a second of processor time, so it
    is only used to sign in. Safe to use from several threads.
    """

    def __init__(self, region: str, sign_in: SignIn) -> None:
        self.region = region
        self.sign_in = sign_in
        self.lock = Lock()
        self.credentials: Credentials | None = None
        self.next_renewal = 0.0
        self.clients: dict[str, Any] = {}
        self.library = Session()
        self.library.get_component(
            "response_parser_factory"
        ).set_parser_defaults(timestamp_parser=aws_time)

    def request(
        self,
        service: str,
        operation: str,
        parameters: dict[str, Any],
        deadline: Deadline,
    ) -> dict[str, Any]:
        with self.safe_errors():
            client = self.client(service, deadline)
            deadline.remaining()
            answer = getattr(client, operation)(**parameters)

        return {
            key: value
            for key, value in answer.items()
            if key != "ResponseMetadata"
        }

    def read_file(
        self, bucket: str, key: str, etag: str, deadline: Deadline
    ) -> bytes:
        """Read a file, unless it was replaced since it was listed."""
        with self.safe_errors():
            client = self.client("s3", deadline)
            deadline.remaining()
            answer = client.get_object(Bucket=bucket, Key=key, IfMatch=etag)
            chunks = []

            with closing(answer["Body"]) as body:
                for chunk in body.iter_chunks(CHUNK_BYTES):
                    deadline.remaining()
                    chunks.append(chunk)

        return b"".join(chunks)

    def client(self, service: str, deadline: Deadline) -> Any:
        with self.lock:
            if self.must_renew():
                self.renew(deadline)

            if service not in self.clients:
                assert self.credentials is not None
                self.clients[service] = self.library.create_client(
                    service,
                    region_name=self.region,
                    aws_access_key_id=self.credentials.access_key,
                    aws_secret_access_key=self.credentials.secret_key,
                    aws_session_token=self.credentials.token,
                    config=Config(
                        connect_timeout=5,
                        read_timeout=20,
                        max_pool_connections=CONNECTIONS,
                        retries={"mode": "standard", "total_max_attempts": 3},
                        ignore_configured_endpoint_urls=True,
                    ),
                )

            return self.clients[service]

    def must_renew(self) -> bool:
        if self.credentials is None:
            return True

        end = self.credentials.expiration
        return (
            end is not None
            and end - datetime.now(UTC) < RENEW_BEFORE
            and time.monotonic() >= self.next_renewal
        )

    def renew(self, deadline: Deadline) -> None:
        # A server only gets new credentials shortly before the old ones end.
        self.next_renewal = time.monotonic() + RENEW_EVERY_SECONDS

        try:
            found = self.sign_in(deadline)
        except CollectionError:
            old = self.credentials

            if (
                old is None
                or old.expiration is None
                or old.expiration <= datetime.now(UTC)
            ):
                self.credentials = None
                raise

            return

        if found != self.credentials:
            self.credentials = found
            self.clients = {}

    @contextmanager
    def safe_errors(self) -> Iterator[None]:
        """Turn any failure into a known code. Never pass on AWS's words."""
        try:
            yield
        except CollectionError as error:
            raise ReadError(error.code) from None
        except ClientError as error:
            given = error.response.get("Error", {}).get("Code", "")
            code = next(
                (ours for theirs, ours in ERRORS if given.startswith(theirs)),
                "aws_failure",
            )

            if code == "credentials_expired":
                # Sign in again on the next read.
                with self.lock:
                    self.credentials = None

            raise ReadError(code) from None
        except ParamValidationError:
            raise ReadError("invalid_arguments") from None
        except BotoCoreError:
            raise ReadError("aws_failure") from None
