# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
import json
import os
import sys
from unittest.mock import MagicMock, patch

import pytest

# Set env var before importing config_checker (it initializes DynamoDB at module level)
os.environ.setdefault("TABLE_NAME", "test-table")

# Add validation_function to path so imports work
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..', 'validation_function'))

# Mock boto3 resources before importing app (it creates an sts client at module level,
# and config_checker underneath it creates a dynamodb resource + tagging_api client).
with patch("boto3.resource") as mock_resource, \
     patch("boto3.client") as mock_client:
    from compliance import Compliance
    from exceptions import NonCompliantException, NotApplicableException
    from app import is_tag_change, check_compliance, lambda_handler


# ---------------------------------------------------------------------------
# is_tag_change — the short-circuit predicate
# ---------------------------------------------------------------------------

class TestIsTagChange:
    def test_none_diff_is_always_a_tag_change(self):
        """No prior configuration item (e.g. a brand-new resource at launch) —
        nothing to diff against, so it must always be checked."""
        assert is_tag_change(None) is True

    def test_create_diff_without_tags_is_a_tag_change(self):
        """Regression: AWS Config reports a new resource with changeType CREATE.
        An untagged new resource has no Tags entries, but it must still be checked."""
        diff = {
            "changeType": "CREATE",
            "changedProperties": {"Configuration.GroupName": {"changeType": "CREATE"}},
        }
        assert is_tag_change(diff) is True

    def test_update_diff_without_tag_entries_is_not_a_tag_change(self):
        diff = {
            "changeType": "UPDATE",
            "changedProperties": {"Configuration.InstanceType": {"changeType": "UPDATE"}},
        }
        assert is_tag_change(diff) is False

    def test_diff_with_tag_change(self):
        diff = {"changedProperties": {"Tags.CostCenter": {"changeType": "CREATE"}}}
        assert is_tag_change(diff) is True

    def test_diff_with_only_non_tag_change(self):
        """Existing resource changed (e.g. resized), but not its tags."""
        diff = {"changedProperties": {"Configuration.InstanceType": {"changeType": "UPDATE"}}}
        assert is_tag_change(diff) is False

    def test_diff_with_mixed_changes_is_a_tag_change(self):
        """If ANY changed property touches tags, treat it as a tag change —
        even if other, unrelated properties changed at the same time."""
        diff = {
            "changedProperties": {
                "Configuration.InstanceType": {"changeType": "UPDATE"},
                "Tags.Environment": {"changeType": "UPDATE"},
            }
        }
        assert is_tag_change(diff) is True

    def test_diff_with_no_changed_properties(self):
        """A diff object with an empty changedProperties map — treat as non-tag."""
        diff = {"changedProperties": {}}
        assert is_tag_change(diff) is False

    def test_diff_missing_changed_properties_key(self):
        """Defensive: a malformed/unexpected diff shape shouldn't raise."""
        assert is_tag_change({}) is False


# ---------------------------------------------------------------------------
# lambda_handler — functional test of the short-circuit wired end-to-end
# ---------------------------------------------------------------------------

def make_event(configuration_item_diff, resource_tags_present=True):
    """Build a minimal, valid Config custom-rule event payload."""
    configuration_item = {
        "ARN": "arn:aws:ec2:eu-west-1:123456789012:instance/i-0abc123",
        "awsAccountId": "123456789012",
        "resourceType": "AWS::EC2::Instance",
        "resourceId": "i-0abc123",
        "configurationItemCaptureTime": "2024-01-01T00:00:00.000Z",
        "tags": {"Environment": "Production"} if resource_tags_present else {},
    }
    invoking_event = {
        "configurationItemDiff": configuration_item_diff,
        "configurationItem": configuration_item,
    }
    return {
        "invokingEvent": json.dumps(invoking_event),
        "ruleParameters": json.dumps({"ExecutionRole": "arn:aws:iam::123456789012:role/TestRole"}),
        "resultToken": "test-token",
    }


@pytest.fixture
def mocked_aws(monkeypatch):
    """Mock the sts assume_role call and the config client's put_evaluations
    so lambda_handler can run without real AWS access."""
    mock_sts = MagicMock()
    mock_sts.assume_role.return_value = {
        "Credentials": {
            "AccessKeyId": "AKIA...",
            "SecretAccessKey": "secret",
            "SessionToken": "token",
        }
    }
    monkeypatch.setattr("app.sts_client", mock_sts)

    mock_config_client = MagicMock()
    mock_config_client.put_evaluations.return_value = {"FailedEvaluations": []}

    def fake_boto3_client(service_name, **kwargs):
        if service_name == "config":
            return mock_config_client
        return MagicMock()

    monkeypatch.setattr("app.boto3.client", fake_boto3_client)
    return mock_config_client


class TestLambdaHandlerShortCircuit:
    def test_non_tag_change_on_existing_resource_skips_check(self, mocked_aws, monkeypatch):
        """Core case: an existing resource had a non-tag change — the handler
        must not call check_compliance (and therefore never touch DynamoDB),
        and must report NOT_APPLICABLE back to Config."""
        mock_check_compliance = MagicMock()
        monkeypatch.setattr("app.check_compliance", mock_check_compliance)

        diff = {"changedProperties": {"Configuration.InstanceType": {"changeType": "UPDATE"}}}
        event = make_event(configuration_item_diff=diff, resource_tags_present=False)

        lambda_handler(event, None)

        mock_check_compliance.assert_not_called()
        evaluation = mocked_aws.put_evaluations.call_args.kwargs["Evaluations"][0]
        assert evaluation["ComplianceType"] == Compliance.NOT_APPLICABLE.value

    def test_new_untagged_resource_with_create_diff_runs_full_check(self, mocked_aws, monkeypatch):
        """Regression found in a live deployment: AWS Config sends a CREATE diff for a
        new resource. A new untagged resource must be evaluated and reported as
        non-compliant, not skipped as NOT_APPLICABLE."""
        mock_check_compliance = MagicMock(return_value=(Compliance.NON_COMPLIANT, "missing required tag"))
        monkeypatch.setattr("app.check_compliance", mock_check_compliance)

        diff = {
            "changeType": "CREATE",
            "changedProperties": {"Configuration.GroupName": {"changeType": "CREATE"}},
        }
        event = make_event(configuration_item_diff=diff, resource_tags_present=False)

        lambda_handler(event, None)

        mock_check_compliance.assert_called_once()
        evaluation = mocked_aws.put_evaluations.call_args.kwargs["Evaluations"][0]
        assert evaluation["ComplianceType"] == Compliance.NON_COMPLIANT.value

    def test_new_resource_with_null_diff_runs_full_check(self, mocked_aws, monkeypatch):
        """A brand-new resource (first configuration item, diff is None) must
        always run the full check, even though there's nothing to diff."""
        mock_check_compliance = MagicMock(return_value=(Compliance.NON_COMPLIANT, "missing required tag"))
        monkeypatch.setattr("app.check_compliance", mock_check_compliance)

        event = make_event(configuration_item_diff=None, resource_tags_present=False)

        lambda_handler(event, None)

        mock_check_compliance.assert_called_once()
        evaluation = mocked_aws.put_evaluations.call_args.kwargs["Evaluations"][0]
        assert evaluation["ComplianceType"] == Compliance.NON_COMPLIANT.value

    def test_tag_change_on_existing_resource_runs_full_check(self, mocked_aws, monkeypatch):
        """An existing resource whose diff shows a tag edit must still run
        the full check."""
        mock_check_compliance = MagicMock(return_value=(Compliance.COMPLIANT, None))
        monkeypatch.setattr("app.check_compliance", mock_check_compliance)

        diff = {"changedProperties": {"Tags.CostCenter": {"changeType": "UPDATE"}}}
        event = make_event(configuration_item_diff=diff, resource_tags_present=True)

        lambda_handler(event, None)

        mock_check_compliance.assert_called_once()
        evaluation = mocked_aws.put_evaluations.call_args.kwargs["Evaluations"][0]
        assert evaluation["ComplianceType"] == Compliance.COMPLIANT.value

    def test_short_circuit_still_reports_to_config(self, mocked_aws, monkeypatch):
        """Even when skipped, Config must still receive a PutEvaluations call —
        we never want a resource left with no evaluation result at all."""
        mock_check_compliance = MagicMock()
        monkeypatch.setattr("app.check_compliance", mock_check_compliance)

        diff = {"changedProperties": {}}
        event = make_event(configuration_item_diff=diff)

        lambda_handler(event, None)

        mocked_aws.put_evaluations.assert_called_once()


class TestLambdaHandlerLogging:
    def test_credentials_and_configuration_item_are_not_logged(self, mocked_aws, monkeypatch, capsys):
        """The handler must never write the assumed-role credentials or the full
        configuration item to the logs."""
        monkeypatch.setattr("app.check_compliance", MagicMock(return_value=(Compliance.COMPLIANT, None)))

        event = make_event(configuration_item_diff=None)
        lambda_handler(event, None)

        output = capsys.readouterr().out
        for secret in ("AKIA...", "secret", "token", "SecretAccessKey", "SessionToken", "test-token"):
            assert secret not in output
        assert "configuration_item =" not in output
