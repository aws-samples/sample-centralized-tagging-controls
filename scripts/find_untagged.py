#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""
Find resources missing required tags based on tagging dictionary rules.

Usage:
    python scripts/find_untagged.py --table TABLE_NAME [--region REGION] [--profile PROFILE] [--tag Project] [--csv output.csv]
"""

import argparse
import csv
import sys

import boto3
from boto3.dynamodb.conditions import Key


def get_required_tags(table):
    """Get all enabled required tag rules from DynamoDB."""
    response = table.scan()
    rules = []
    for item in response.get("Items", []):
        if item.get("Enabled") and item.get("Required"):
            rules.append(item)
    return rules


def get_all_resources(tagging_client):
    """Get all taggable resources and their tags."""
    resources = []
    paginator = tagging_client.get_paginator("get_resources")
    for page in paginator.paginate(ResourcesPerPage=100):
        for r in page.get("ResourceTagMappingList", []):
            tags = {t["Key"]: t["Value"] for t in r.get("Tags", [])}
            resources.append({"ARN": r["ResourceARN"], "Tags": tags})
    return resources


def arn_to_resource_type(arn):
    """Best-effort map an ARN to a CloudFormation resource type.

    e.g. arn:aws:ec2:eu-west-1:123:instance/i-abc  -> AWS::EC2::Instance
         arn:aws:s3:::my-bucket                     -> AWS::S3::Bucket
    Returns None if it can't be determined.
    """
    # arn:partition:service:region:account:resource-type/resource-id
    #                                        or resource-type:resource-id
    parts = arn.split(":", 5)
    if len(parts) < 6:
        return None
    service = parts[2]
    resource = parts[5]
    # resource can be "type/id", "type:id", or just "id" (e.g. S3 bucket)
    if "/" in resource:
        res_type = resource.split("/", 1)[0]
    elif ":" in resource:
        res_type = resource.split(":", 1)[0]
    else:
        res_type = resource  # e.g. S3 bucket name — treat the whole thing as the type slot

    service_map = {
        "ec2": "EC2", "s3": "S3", "rds": "RDS", "lambda": "Lambda",
        "dynamodb": "DynamoDB", "iam": "IAM", "sns": "SNS", "sqs": "SQS",
        "kms": "KMS", "elasticloadbalancing": "ElasticLoadBalancingV2",
        "cloudformation": "CloudFormation", "ecs": "ECS", "eks": "EKS",
    }
    service_pascal = service_map.get(service, service.upper())

    # S3 buckets have no explicit type token in the ARN
    if service == "s3":
        return "AWS::S3::Bucket"

    res_type_pascal = res_type[:1].upper() + res_type[1:] if res_type else ""
    if not res_type_pascal:
        return None
    return f"AWS::{service_pascal}::{res_type_pascal}"


def rule_matches_resource_type(rule_resource_type, resource_type):
    """Return True if a rule's ResourceType (possibly a trailing wildcard) applies.

    Supports:
      AWS::*                 -> matches everything
      AWS::EC2::*            -> matches AWS::EC2::Instance, AWS::EC2::Volume, ...
      AWS::EC2::Instance     -> exact match only
    If we couldn't determine the resource's type, fall back to applying the rule
    (fail-open) so we don't silently skip a resource.
    """
    if resource_type is None:
        return True
    if rule_resource_type.endswith("::*"):
        prefix = rule_resource_type[:-1]  # keep trailing "::" -> "AWS::EC2::"
        base = rule_resource_type[:-3]    # drop "::*"        -> "AWS::EC2"
        if base == "AWS":  # "AWS::*" matches all
            return resource_type.startswith("AWS::")
        return resource_type == base or resource_type.startswith(prefix)
    return rule_resource_type == resource_type


def check_resource(resource, rules):
    """Check a resource against rules. Returns list of missing/invalid tags."""
    arn = resource["ARN"]
    tags = resource["Tags"]
    resource_type = arn_to_resource_type(arn)
    issues = []
    for rule in rules:
        if not rule_matches_resource_type(rule["ResourceType"], resource_type):
            continue
        tag_key = rule["Tag"]
        if tag_key not in tags:
            issues.append({"tag": tag_key, "issue": "MISSING"})
        elif rule.get("Values") and tags[tag_key] not in rule["Values"]:
            issues.append({"tag": tag_key, "issue": f"INVALID value: {tags[tag_key]}"})
    return issues


def main():
    parser = argparse.ArgumentParser(description="Find resources missing required tags")
    parser.add_argument("--table", required=True, help="DynamoDB tagging dictionary table name")
    parser.add_argument("--region", default=None, help="AWS Region (default: from your AWS profile or AWS_REGION)")
    parser.add_argument("--profile", default=None)
    parser.add_argument("--tag", action="append", help="Only check specific tag(s), e.g. --tag Project --tag Environment")
    parser.add_argument("--csv", default=None, help="Output CSV file path")
    args = parser.parse_args()

    session_kwargs = {"region_name": args.region}
    if args.profile:
        session_kwargs["profile_name"] = args.profile
    session = boto3.Session(**session_kwargs)

    table = session.resource("dynamodb").Table(args.table)
    tagging_client = session.client("resourcegroupstaggingapi")

    print("Loading tagging rules...")
    rules = get_required_tags(table)
    if args.tag:
        rules = [r for r in rules if r["Tag"] in args.tag]
    print(f"  {len(rules)} required tag rule(s) to check")

    print("Scanning resources...")
    resources = get_all_resources(tagging_client)
    print(f"  {len(resources)} resources found")

    non_compliant = []
    for resource in resources:
        issues = check_resource(resource, rules)
        if issues:
            non_compliant.append({"ARN": resource["ARN"], "Tags": resource["Tags"], "Issues": issues})

    # Print results
    print(f"\n{'='*60}")
    print(f"  COMPLIANT:     {len(resources) - len(non_compliant)}")
    print(f"  NON-COMPLIANT: {len(non_compliant)}")
    print(f"{'='*60}\n")

    for item in non_compliant:
        print(f"  {item['ARN']}")
        for issue in item["Issues"]:
            print(f"    - {issue['tag']}: {issue['issue']}")

    # Optional CSV output
    if args.csv:
        with open(args.csv, "w", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(["ARN", "MissingTag", "Issue"])
            for item in non_compliant:
                for issue in item["Issues"]:
                    writer.writerow([item["ARN"], issue["tag"], issue["issue"]])
        print(f"\nCSV written to {args.csv}")


if __name__ == "__main__":
    main()
