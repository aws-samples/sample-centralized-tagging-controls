#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""
Tagging Dictionary Rule Loader

Loads tagging rules from a JSON file into the DynamoDB TagDictionary table.
Supports both flat list format and hierarchical org structure.

Usage:
    python scripts/load_rules.py --table TABLE_NAME --rules tagging_rules.json [--region REGION] [--profile PROFILE] [--dry-run]
"""

import argparse
import json
import re
import sys
from dataclasses import dataclass, asdict
from typing import List, Optional

import boto3


@dataclass
class TagRule:
    ResourceType: str
    Tag: str
    Enabled: bool
    Required: bool
    ValuePattern: Optional[str] = None
    Values: Optional[List[str]] = None
    AccountIds: Optional[List[str]] = None
    DefaultValue: Optional[str] = None
    ProjectFilter: Optional[List[str]] = None


def validate_rule(rule: dict, index: int) -> TagRule:
    """Validate a rule dict and return a TagRule dataclass."""
    required_fields = ["ResourceType", "Tag", "Enabled", "Required"]
    for field in required_fields:
        if field not in rule:
            raise ValueError(f"Rule {index}: missing required field '{field}'")

    if not re.match(r"^AWS::", rule["ResourceType"]):
        raise ValueError(f"Rule {index}: ResourceType must start with 'AWS::' (got '{rule['ResourceType']}')")

    if rule.get("ValuePattern"):
        try:
            re.compile(rule["ValuePattern"])
        except re.error as e:
            raise ValueError(f"Rule {index}: invalid regex in ValuePattern: {e}")

    return TagRule(
        ResourceType=rule["ResourceType"],
        Tag=rule["Tag"],
        Enabled=rule["Enabled"],
        Required=rule["Required"],
        ValuePattern=rule.get("ValuePattern"),
        Values=rule.get("Values", []),
        AccountIds=rule.get("AccountIds", []),
        DefaultValue=rule.get("DefaultValue"),
        ProjectFilter=rule.get("ProjectFilter"),
    )


def flatten_hierarchical(data: dict) -> list:
    """Flatten hierarchical org structure into flat rule list."""
    rules = []

    for rule in data.get("global_rules", []):
        rule.setdefault("AccountIds", [])
        rules.append(rule)

    for bu_name, bu_config in data.get("business_units", {}).items():
        account_ids = bu_config.get("account_ids", [])
        for rule in bu_config.get("rules", []):
            rule["AccountIds"] = account_ids
            rules.append(rule)

    for category, category_rules in data.get("resource_specific", {}).items():
        for rule in category_rules:
            rule.setdefault("AccountIds", [])
            rules.append(rule)

    for override in data.get("overrides", []):
        rules.append(override)

    return rules


def load_rules_file(path: str) -> list:
    """Load and parse rules from JSON file. Handles both flat and hierarchical formats."""
    with open(path) as f:
        data = json.load(f)

    if isinstance(data, list):
        return data
    elif isinstance(data, dict):
        return flatten_hierarchical(data)
    else:
        raise ValueError("Rules file must be a JSON array or object")


def main():
    parser = argparse.ArgumentParser(description="Load tagging rules into DynamoDB")
    parser.add_argument("--table", required=True, help="DynamoDB table name")
    parser.add_argument("--rules", required=True, help="Path to rules JSON file")
    parser.add_argument("--region", default=None, help="AWS Region (default: from your AWS profile or AWS_REGION)")
    parser.add_argument("--profile", default=None)
    parser.add_argument("--dry-run", action="store_true", help="Validate only, don't write")
    args = parser.parse_args()

    raw_rules = load_rules_file(args.rules)
    validated = []
    for i, rule in enumerate(raw_rules):
        validated.append(validate_rule(rule, i))
    print(f"Validated {len(validated)} rules.")

    if args.dry_run:
        for r in validated:
            print(f"  {r.ResourceType} / {r.Tag} (required={r.Required}, accounts={r.AccountIds}, projects={r.ProjectFilter})")
        print("Dry run complete — no writes performed.")
        return

    session_kwargs = {"region_name": args.region}
    if args.profile:
        session_kwargs["profile_name"] = args.profile
    session = boto3.Session(**session_kwargs)
    table = session.resource("dynamodb").Table(args.table)

    with table.batch_writer() as batch:
        for r in validated:
            item = {k: v for k, v in asdict(r).items() if v is not None}
            batch.put_item(Item=item)
            print(f"  Written: {r.ResourceType} / {r.Tag}")

    print(f"Done. {len(validated)} rules loaded into {args.table}.")


if __name__ == "__main__":
    main()
