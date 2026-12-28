import json
import unittest
from unittest.mock import Mock

from botocore.session import Session
from botocore.validate import validate_parameters

from collector.connectors.cloudtrail import CloudTrailConnector
from collector.execution import CollectionError, Deadline
from tests.investigator.test_executor import CONFIG


class CloudTrailCollectionTests(unittest.TestCase):
    def test_sdk_shape_scope_and_native_identity(self) -> None:
        identifier = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        original = {
            "eventID": identifier,
            "eventTime": "1970-01-01T00:16:39Z",
            "recipientAccountId": CONFIG["account_id"],
            "awsRegion": CONFIG["region"],
            "eventCategory": "Management",
            "eventName": "UpdateFunctionConfiguration",
        }
        configuration = {
            **CONFIG,
            "tool_packages": [*CONFIG["tool_packages"], "hermes-cloudtrail"],
            "cloudtrail_resource_names": ["loader"],
        }
        client = Mock()
        client.call.return_value = {
            "Events": [
                {
                    "EventId": identifier,
                    "EventTime": "1970-01-01T00:16:39Z",
                    "Resources": [{"ResourceName": "loader"}],
                    "CloudTrailEvent": json.dumps(original),
                }
            ]
        }
        reader = CloudTrailConnector(configuration, client)
        source = reader.resolve(
            {
                "connector": "cloudtrail",
                "region": CONFIG["region"],
                "location": "loader",
            }
        )
        page = reader.read(source, 900000, 1000000, None, Deadline(60))
        self.assertEqual(page.events[0].identifier, identifier)
        self.assertEqual(page.events[0].timestamp, 999000)
        self.assertEqual(page.events[0].payload, original)
        self.assertIsNone(page.continuation)
        service, operation, arguments, _ = client.call.call_args.args
        self.assertEqual((service, operation), ("cloudtrail", "lookup-events"))
        request = {
            "LookupAttributes": json.loads(arguments[1]),
            "StartTime": arguments[arguments.index("--start-time") + 1],
            "EndTime": arguments[arguments.index("--end-time") + 1],
            "MaxResults": int(arguments[arguments.index("--max-results") + 1]),
        }
        shape = (
            Session()
            .get_service_model("cloudtrail")
            .operation_model("LookupEvents")
            .input_shape
        )
        assert shape is not None
        validate_parameters(request, shape)
        original["recipientAccountId"] = "999999999999"
        client.call.return_value["Events"][0]["CloudTrailEvent"] = json.dumps(
            original
        )
        with self.assertRaises(CollectionError):
            reader.read(source, 900000, 1000000, None, Deadline(60))
