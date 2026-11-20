# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
import sys
import os
import pytest

# Set env var before importing config_checker (it initializes DynamoDB at module level)
os.environ.setdefault("TABLE_NAME", "test-table")

# Add validation_function to path so imports work
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..', 'validation_function'))

from unittest.mock import patch, MagicMock

# Mock boto3 resources before importing config_checker
with patch("boto3.resource") as mock_resource, \
     patch("boto3.client") as mock_client:
    from models import Resource, TagRule
    from exceptions import NonCompliantException
    from config_checker import (
        filter_rules_by_account,
        filter_rules_by_project,
        validate_tag_existence,
        validate_tag_regex,
        validate_tag_values,
        validate_resource_tags,
    )


# --- Helpers ---

def make_resource(tags=None, resource_type="AWS::EC2::Instance", resource_id="i-123", arn="arn:aws:ec2:us-east-1:123456789012:instance/i-123"):
    return Resource(resource_type, resource_id, arn, tags or {})


def make_rule(**overrides):
    defaults = dict(ResourceType="AWS::EC2::*", Tag="Environment", Required=True, Enabled=True, Values=["Production", "Staging"], AccountIds=[], ProjectFilter=None)
    defaults.update(overrides)
    return TagRule(**defaults)


# --- validate_tag_existence ---

class TestValidateTagExistence:
    def test_tag_present(self):
        resource = make_resource(tags={"Environment": "Production"})
        validate_tag_existence(make_rule(), resource)  # should not raise

    def test_tag_missing(self):
        resource = make_resource(tags={})
        with pytest.raises(NonCompliantException, match="missing required tag Environment"):
            validate_tag_existence(make_rule(), resource)


# --- validate_tag_values ---

class TestValidateTagValues:
    def test_valid_value(self):
        resource = make_resource(tags={"Environment": "Production"})
        validate_tag_values(make_rule(), resource)

    def test_invalid_value(self):
        resource = make_resource(tags={"Environment": "InvalidValue"})
        with pytest.raises(NonCompliantException, match="violates dictionary"):
            validate_tag_values(make_rule(), resource)

    def test_tag_absent_no_error(self):
        """If tag is absent, validate_tag_values does not raise (existence is checked separately)."""
        resource = make_resource(tags={})
        validate_tag_values(make_rule(), resource)

    def test_empty_values_list_rejects_any_value(self):
        """An empty Values list means no value is allowed."""
        resource = make_resource(tags={"Environment": "Anything"})
        with pytest.raises(NonCompliantException):
            validate_tag_values(make_rule(Values=[]), resource)


# --- validate_tag_regex ---

class TestValidateTagRegex:
    def test_matching_pattern(self):
        resource = make_resource(tags={"CostCenter": "CC-1234"})
        rule = make_rule(Tag="CostCenter", ValuePattern="^CC-[0-9]{4}$")
        validate_tag_regex(rule, resource)

    def test_non_matching_pattern(self):
        resource = make_resource(tags={"CostCenter": "INVALID"})
        rule = make_rule(Tag="CostCenter", ValuePattern="^CC-[0-9]{4}$")
        with pytest.raises(NonCompliantException, match="violates dictionary regex pattern"):
            validate_tag_regex(rule, resource)

    def test_no_pattern_skips(self):
        resource = make_resource(tags={"Environment": "anything"})
        rule = make_rule(ValuePattern=None)
        validate_tag_regex(rule, resource)  # should not raise

    def test_missing_tag_does_not_raise_typeerror(self):
        """Regression (bug #4): a required tag that is absent must not blow up
        validate_tag_regex with a TypeError from re.fullmatch(pattern, None)."""
        resource = make_resource(tags={})  # CostCenter absent
        rule = make_rule(Tag="CostCenter", ValuePattern="^CC-[0-9]{4}$")
        # Must return cleanly (existence is enforced elsewhere), not raise TypeError.
        validate_tag_regex(rule, resource)


# --- validate_resource_tags (integration of the above) ---

class TestValidateResourceTags:
    def test_compliant_resource(self):
        resource = make_resource(tags={"Environment": "Production"})
        validate_resource_tags([make_rule()], resource)

    def test_missing_required_tag(self):
        resource = make_resource(tags={})
        with pytest.raises(NonCompliantException):
            validate_resource_tags([make_rule()], resource)

    def test_wrong_value(self):
        resource = make_resource(tags={"Environment": "Bad"})
        with pytest.raises(NonCompliantException):
            validate_resource_tags([make_rule()], resource)

    def test_regex_rule(self):
        resource = make_resource(tags={"CostCenter": "CC-9999"})
        rule = make_rule(Tag="CostCenter", ValuePattern="^CC-[0-9]{4}$", Values=None)
        validate_resource_tags([rule], resource)

    def test_optional_tag_absent_is_ok(self):
        resource = make_resource(tags={})
        rule = make_rule(Required=False)
        validate_resource_tags([rule], resource)

    def test_optional_tag_wrong_value(self):
        resource = make_resource(tags={"Environment": "Bad"})
        rule = make_rule(Required=False)
        with pytest.raises(NonCompliantException):
            validate_resource_tags([rule], resource)


# --- filter_rules_by_account ---

class TestFilterRulesByAccount:
    def test_no_account_filter_matches_all(self):
        rules = [make_rule(AccountIds=[])]
        assert len(filter_rules_by_account(rules, "111111111111")) == 1

    def test_matching_account(self):
        rules = [make_rule(AccountIds=["111111111111"])]
        assert len(filter_rules_by_account(rules, "111111111111")) == 1

    def test_non_matching_account(self):
        rules = [make_rule(AccountIds=["222222222222"])]
        assert len(filter_rules_by_account(rules, "111111111111")) == 0


# --- filter_rules_by_project ---

class TestFilterRulesByProject:
    def test_no_project_filter_matches_all(self):
        resource = make_resource(tags={"Project": "MyApp"})
        rules = [make_rule(ProjectFilter=None)]
        assert len(filter_rules_by_project(rules, resource)) == 1

    def test_matching_project(self):
        resource = make_resource(tags={"Project": "PaymentService"})
        rules = [make_rule(ProjectFilter=["PaymentService", "CheckoutService"])]
        assert len(filter_rules_by_project(rules, resource)) == 1

    def test_non_matching_project(self):
        resource = make_resource(tags={"Project": "OtherApp"})
        rules = [make_rule(ProjectFilter=["PaymentService"])]
        assert len(filter_rules_by_project(rules, resource)) == 0

    def test_no_project_tag_on_resource_skips_filtered_rules(self):
        resource = make_resource(tags={})
        rules = [make_rule(ProjectFilter=["PaymentService"])]
        assert len(filter_rules_by_project(rules, resource)) == 0

    def test_no_project_tag_on_resource_keeps_unfiltered_rules(self):
        resource = make_resource(tags={})
        rules = [make_rule(ProjectFilter=None)]
        assert len(filter_rules_by_project(rules, resource)) == 1

    def test_mixed_rules(self):
        """Global rules + project-specific rules: only matching ones returned."""
        resource = make_resource(tags={"Project": "AppA"})
        rules = [
            make_rule(Tag="Environment", ProjectFilter=None),       # global — should match
            make_rule(Tag="PCI", ProjectFilter=["AppA"]),           # matches AppA — should match
            make_rule(Tag="HIPAA", ProjectFilter=["AppB"]),         # matches AppB only — should NOT match
        ]
        result = filter_rules_by_project(rules, resource)
        assert len(result) == 2
        assert {r.Tag for r in result} == {"Environment", "PCI"}


# --- items created by hand may omit optional fields ---

class TestOptionalFieldsMayBeMissing:
    def test_missing_account_ids_applies_to_all_accounts(self):
        rules = [make_rule(AccountIds=None)]
        assert len(filter_rules_by_account(rules, "111111111111")) == 1

    def test_missing_values_rejects_any_value_without_raising_typeerror(self):
        resource = make_resource(tags={"Environment": "Anything"})
        with pytest.raises(NonCompliantException):
            validate_tag_values(make_rule(Values=None), resource)
