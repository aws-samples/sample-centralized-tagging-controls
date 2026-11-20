#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""
Tag untagged resources using the tagging dictionary's DefaultValue rules.

For each untagged resource this reads the tagging dictionary (DynamoDB), finds the
required rules that apply to that resource type AND have a DefaultValue, and applies
the missing tags. This mirrors the SSM remediation runbook's behavior — the tags
applied come from the dictionary (policy as data), not a hardcoded value.

Usage:
    aws resourcegroupstaggingapi get-resources --tags-per-page 100 --region <region> \
        | python3 scripts/tag_untagged.py --table TABLE_NAME [--region <region>] [--dry-run]
"""

import argparse
import json
import sys

import boto3
from boto3.dynamodb.conditions import Key


def arn_to_resource_type(arn):
    """Best-effort map an ARN to a CloudFormation resource type (e.g. AWS::EC2::Instance)."""
    parts = arn.split(":", 5)
    if len(parts) < 6:
        return None
    service = parts[2]
    resource = parts[5]
    if service == "s3":
        return "AWS::S3::Bucket"
    if "/" in resource:
        res_type = resource.split("/", 1)[0]
    elif ":" in resource:
        res_type = resource.split(":", 1)[0]
    else:
        res_type = resource
    service_map = {
        "ec2": "EC2", "s3": "S3", "rds": "RDS", "lambda": "Lambda",
        "dynamodb": "DynamoDB", "iam": "IAM", "sns": "SNS", "sqs": "SQS",
        "kms": "KMS", "elasticloadbalancing": "ElasticLoadBalancingV2",
        "cloudformation": "CloudFormation", "ecs": "ECS", "eks": "EKS",
    }
    service_pascal = service_map.get(service, service.upper())
    res_type_pascal = res_type[:1].upper() + res_type[1:] if res_type else ""
    if not res_type_pascal:
        return None
    return f"AWS::{service_pascal}::{res_type_pascal}"


def wildcard_keys(resource_type):
    """Build the dictionary lookup keys for a resource type (AWS::*, AWS::EC2::*, exact)."""
    if not resource_type:
        return ["AWS::*"]
    parts = resource_type.split("::")
    keys = []
    for i in range(len(parts) - 1):
        keys.append("::".join(parts[: i + 1]) + "::*")
    keys.append(resource_type)
    return keys


def get_default_tags_for_type(table, resource_type):
    """Query the dictionary for required, enabled rules with a DefaultValue for this type."""
    tags = {}
    for key in wildcard_keys(resource_type):
        response = table.query(KeyConditionExpression=Key("ResourceType").eq(key))
        for item in response.get("Items", []):
            if item.get("Enabled") and item.get("Required") and item.get("DefaultValue"):
                tags[item["Tag"]] = item["DefaultValue"]
    return tags


def main():
    parser = argparse.ArgumentParser(
        description="Tag untagged resources using the tagging dictionary's DefaultValue rules"
    )
    parser.add_argument("--table", required=True, help="DynamoDB tagging dictionary table name")
    parser.add_argument("--region", default=None, help="AWS Region (default: from your AWS profile or AWS_REGION)")
    parser.add_argument("--profile", default=None)
    parser.add_argument("--dry-run", action="store_true", help="Show what would be tagged without applying")
    args = parser.parse_args()

    data = json.load(sys.stdin)
    untagged = [r["ResourceARN"] for r in data.get("ResourceTagMappingList", []) if not r.get("Tags")]

    if not untagged:
        print("No untagged resources found.")
        return

    print(f"Found {len(untagged)} untagged resource(s).\n")

    session_kwargs = {"region_name": args.region}
    if args.profile:
        session_kwargs["profile_name"] = args.profile
    session = boto3.Session(**session_kwargs)
    table = session.resource("dynamodb").Table(args.table)
    client = session.client("resourcegroupstaggingapi")

    # Resolve, per resource, the tags to apply from the dictionary.
    plan = {}  # arn -> {tag: value}
    type_cache = {}  # resource_type -> {tag: value}
    for arn in untagged:
        resource_type = arn_to_resource_type(arn)
        if resource_type not in type_cache:
            type_cache[resource_type] = get_default_tags_for_type(table, resource_type)
        default_tags = type_cache[resource_type]
        if default_tags:
            plan[arn] = default_tags
        else:
            print(f"  SKIP (no DefaultValue rules for {resource_type}): {arn}")

    if not plan:
        print("\nNothing to tag — no matching dictionary rules with DefaultValue.")
        return

    if args.dry_run:
        for arn, tags in plan.items():
            print(f"  [DRY RUN] Would tag {arn} with {tags}")
        print(f"\nDry run complete. Run without --dry-run to apply tags.")
        return

    # Group by identical tag set so we can batch tag_resources calls (batches of 20).
    from collections import defaultdict
    groups = defaultdict(list)
    for arn, tags in plan.items():
        groups[tuple(sorted(tags.items()))].append(arn)

    tagged_count = 0
    for tag_items, arns in groups.items():
        tags = dict(tag_items)
        for i in range(0, len(arns), 20):
            batch = arns[i:i + 20]
            response = client.tag_resources(ResourceARNList=batch, Tags=tags)
            failed = response.get("FailedResourcesMap", {})
            for arn in batch:
                if arn in failed:
                    print(f"  FAILED: {arn} - {failed[arn].get('ErrorMessage')}")
                else:
                    print(f"  TAGGED: {arn} with {tags}")
                    tagged_count += 1

    print(f"\nDone. Tagged {tagged_count} resource(s) using dictionary defaults.")


if __name__ == "__main__":
    main()
