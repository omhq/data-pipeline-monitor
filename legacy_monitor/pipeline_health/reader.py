import tempfile
from pathlib import Path
from typing import Any

from collector.execution import CollectionError, Deadline
from collector.providers.aws.client import AwsClient
from collector.providers.aws.identity import AwsIdentity

from .evidence import EvidenceReader, EvidenceUnavailable

MAX_KEYS = 20


class HostReader(EvidenceReader):
    """Reads approved targets with the monitoring host's credentials."""

    def __init__(
        self, client: AwsClient, store: Path, deadline: Deadline
    ) -> None:
        super().__init__(store)
        self.client = client
        self.deadline = deadline

    @classmethod
    def load(
        cls, configuration: dict[str, Any], store: Path, deadline: Deadline
    ) -> HostReader:
        return cls(AwsClient(AwsIdentity.load(configuration)), store, deadline)

    def list_objects(self, bucket: str, prefix: str) -> dict[str, Any]:
        try:
            return self.client.call(
                "s3api",
                "list-objects-v2",
                [
                    "--bucket",
                    bucket,
                    "--prefix",
                    prefix,
                    "--max-keys",
                    str(MAX_KEYS),
                    "--expected-bucket-owner",
                    self.client.identity.account_id,
                ],
                self.deadline,
            )
        except CollectionError as error:
            raise EvidenceUnavailable(error.code) from None

    def read_object(self, bucket: str, key: str, max_bytes: int) -> bytes:
        with tempfile.TemporaryDirectory() as directory:
            body = Path(directory) / "object"

            try:
                self.client.call(
                    "s3api",
                    "get-object",
                    [
                        "--bucket",
                        bucket,
                        "--key",
                        key,
                        "--expected-bucket-owner",
                        self.client.identity.account_id,
                        str(body),
                    ],
                    self.deadline,
                )

                # The object may have grown since it was listed.
                if body.stat().st_size > max_bytes:
                    raise EvidenceUnavailable("object_too_large")

                return body.read_bytes()
            except CollectionError as error:
                raise EvidenceUnavailable(error.code) from None
            except OSError:
                raise EvidenceUnavailable("object_read_failed") from None
