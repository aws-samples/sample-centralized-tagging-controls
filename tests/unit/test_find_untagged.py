# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
import os
import sys

# Add scripts to path
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..', 'scripts'))

from find_untagged import arn_to_resource_type, rule_matches_resource_type, check_resource


# --- arn_to_resource_type ---

class TestArnToResourceType:
    def test_s3_bucket(self):
        assert arn_to_resource_type("arn:aws:s3:::my-bucket") == "AWS::S3::Bucket"

    def test_ec2_instance(self):
        assert arn_to_resource_type(
            "arn:aws:ec2:eu-west-1:123456789012:instance/i-abc"
        ) == "AWS::EC2::Instance"

    def test_lambda_function(self):
        assert arn_to_resource_type(
            "arn:aws:lambda:eu-west-1:123456789012:function:my-fn"
        ) == "AWS::Lambda::Function"

    def test_malformed_arn_returns_none(self):
        assert arn_to_resource_type("not-an-arn") is None


# --- rule_matches_resource_type ---

class TestRuleMatchesResourceType:
    def test_aws_wildcard_matches_all(self):
        assert rule_matches_resource_type("AWS::*", "AWS::S3::Bucket") is True
        assert rule_matches_resource_type("AWS::*", "AWS::EC2::Instance") is True

    def test_service_wildcard_matches_service(self):
        assert rule_matches_resource_type("AWS::EC2::*", "AWS::EC2::Instance") is True
        assert rule_matches_resource_type("AWS::EC2::*", "AWS::EC2::Volume") is True

    def test_service_wildcard_rejects_other_service(self):
        assert rule_matches_resource_type("AWS::EC2::*", "AWS::S3::Bucket") is False

    def test_exact_match(self):
        assert rule_matches_resource_type("AWS::EC2::Instance", "AWS::EC2::Instance") is True
        assert rule_matches_resource_type("AWS::EC2::Instance", "AWS::EC2::Volume") is False

    def test_unknown_type_fails_open(self):
        # If we couldn't determine the resource type, apply the rule (don't silently skip).
        assert rule_matches_resource_type("AWS::EC2::*", None) is True


# --- check_resource (the bug #1 fix in action) ---

class TestCheckResource:
    def test_ec2_rule_does_not_flag_s3_bucket(self):
        """Regression (bug #1): an EC2-scoped rule must not flag an S3 bucket."""
        rule = {"ResourceType": "AWS::EC2::*", "Tag": "Environment",
                "Required": True, "Enabled": True, "Values": ["Prod", "Dev"]}
        s3 = {"ARN": "arn:aws:s3:::my-bucket", "Tags": {}}
        assert check_resource(s3, [rule]) == []

    def test_global_rule_flags_s3_bucket(self):
        rule = {"ResourceType": "AWS::*", "Tag": "CostCenter",
                "Required": True, "Enabled": True, "Values": []}
        s3 = {"ARN": "arn:aws:s3:::my-bucket", "Tags": {}}
        issues = check_resource(s3, [rule])
        assert issues == [{"tag": "CostCenter", "issue": "MISSING"}]

    def test_ec2_rule_flags_ec2_instance_missing_tag(self):
        rule = {"ResourceType": "AWS::EC2::*", "Tag": "Environment",
                "Required": True, "Enabled": True, "Values": ["Prod", "Dev"]}
        ec2 = {"ARN": "arn:aws:ec2:eu-west-1:123456789012:instance/i-abc", "Tags": {}}
        issues = check_resource(ec2, [rule])
        assert issues == [{"tag": "Environment", "issue": "MISSING"}]

    def test_ec2_rule_flags_invalid_value(self):
        rule = {"ResourceType": "AWS::EC2::*", "Tag": "Environment",
                "Required": True, "Enabled": True, "Values": ["Prod", "Dev"]}
        ec2 = {"ARN": "arn:aws:ec2:eu-west-1:123456789012:instance/i-abc",
               "Tags": {"Environment": "Banana"}}
        issues = check_resource(ec2, [rule])
        assert issues == [{"tag": "Environment", "issue": "INVALID value: Banana"}]

    def test_compliant_ec2_instance_no_issues(self):
        rule = {"ResourceType": "AWS::EC2::*", "Tag": "Environment",
                "Required": True, "Enabled": True, "Values": ["Prod", "Dev"]}
        ec2 = {"ARN": "arn:aws:ec2:eu-west-1:123456789012:instance/i-abc",
               "Tags": {"Environment": "Prod"}}
        assert check_resource(ec2, [rule]) == []
