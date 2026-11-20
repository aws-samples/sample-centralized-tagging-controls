#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""
AWS Organization Discovery for Tagging Dictionary.
Collects org structure, account metadata, existing tags, tag policies,
and resource types to help build a tagging strategy.

Outputs JSON report + optional CSV summary.
Can generate a starter tagging_rules.json from discovered tag keys.
"""

import argparse
import json
import sys
from collections import defaultdict
from datetime import datetime, timezone

import boto3
from botocore.exceptions import ClientError


def get_org_info(org_client):
    """Get org metadata."""
    try:
        org = org_client.describe_organization()["Organization"]
        return {
            "Id": org["Id"],
            "MasterAccountId": org["MasterAccountId"],
            "MasterAccountEmail": org.get("MasterAccountEmail", ""),
        }
    except ClientError as e:
        print(f"  WARN: Cannot describe org: {e}")
        return {}


def get_accounts(org_client):
    """List all accounts with tags."""
    accounts = []
    paginator = org_client.get_paginator("list_accounts")
    for page in paginator.paginate():
        for acct in page["Accounts"]:
            tags = {}
            try:
                resp = org_client.list_tags_for_resource(ResourceId=acct["Id"])
                tags = {t["Key"]: t["Value"] for t in resp.get("Tags", [])}
            except ClientError:
                pass
            accounts.append({
                "Id": acct["Id"],
                "Name": acct["Name"],
                "Email": acct["Email"],
                "Status": acct["Status"],
                "JoinedTimestamp": acct["JoinedTimestamp"].isoformat(),
                "Tags": tags,
            })
    return accounts


def get_ou_tree(org_client, parent_id, depth=0):
    """Recursively build OU hierarchy."""
    ous = []
    try:
        paginator = org_client.get_paginator("list_organizational_units_for_parent")
        for page in paginator.paginate(ParentId=parent_id):
            for ou in page["OrganizationalUnits"]:
                children = get_ou_tree(org_client, ou["Id"], depth + 1)
                # Get accounts directly under this OU
                acct_ids = []
                acct_pag = org_client.get_paginator("list_accounts_for_parent")
                for ap in acct_pag.paginate(ParentId=ou["Id"]):
                    acct_ids.extend([a["Id"] for a in ap["Accounts"]])
                ous.append({
                    "Id": ou["Id"],
                    "Name": ou["Name"],
                    "Depth": depth,
                    "AccountIds": acct_ids,
                    "Children": children,
                })
    except ClientError as e:
        print(f"  WARN: Cannot list OUs for {parent_id}: {e}")
    return ous


def get_tag_policies(org_client):
    """Get tag policies if enabled."""
    policies = []
    try:
        paginator = org_client.get_paginator("list_policies")
        for page in paginator.paginate(Filter="TAG_POLICY"):
            for pol in page["Policies"]:
                detail = org_client.describe_policy(PolicyId=pol["Id"])
                policies.append({
                    "Id": pol["Id"],
                    "Name": pol["Name"],
                    "Description": pol.get("Description", ""),
                    "Content": json.loads(detail["Policy"]["Content"]),
                })
    except ClientError as e:
        if "TagPolicyNotEnabled" not in str(e) and "PolicyTypeNotEnabled" not in str(e):
            print(f"  WARN: Cannot list tag policies: {e}")
    return policies


def get_cost_allocation_tags(ce_client):
    """Get cost allocation tags from billing."""
    tags = []
    try:
        paginator = ce_client.get_paginator("list_cost_allocation_tags")
        for page in paginator.paginate():
            for t in page.get("CostAllocationTags", []):
                tags.append({"Key": t["TagKey"], "Type": t["Type"], "Status": t["Status"]})
    except ClientError as e:
        print(f"  WARN: Cannot list cost allocation tags: {e}")
    return tags


def get_tag_keys(session, region, account_id=None, role_name=None):
    """Get tag keys via Resource Groups Tagging API."""
    try:
        if account_id and role_name:
            sts = session.client("sts")
            creds = sts.assume_role(
                RoleArn=f"arn:aws:iam::{account_id}:role/{role_name}",
                RoleSessionName="org-discovery",
            )["Credentials"]
            client = boto3.client(
                "resourcegroupstaggingapi",
                region_name=region,
                aws_access_key_id=creds["AccessKeyId"],
                aws_secret_access_key=creds["SecretAccessKey"],
                aws_session_token=creds["SessionToken"],
            )
        else:
            client = session.client("resourcegroupstaggingapi", region_name=region)

        keys = []
        paginator = client.get_paginator("get_tag_keys")
        for page in paginator.paginate():
            keys.extend(page.get("TagKeys", []))
        return keys
    except ClientError as e:
        print(f"  WARN: Cannot get tag keys for {account_id or 'management'}: {e}")
        return []


def get_resource_types_from_config(session, region, aggregator_name=None):
    """Get discovered resource types from Config (aggregator or local)."""
    config = session.client("config", region_name=region)
    types = []
    try:
        if aggregator_name:
            # Aggregated counts across all accounts/regions in the aggregator.
            paginator = config.get_paginator("get_aggregate_discovered_resource_counts")
            for page in paginator.paginate(ConfigurationAggregatorName=aggregator_name):
                for r in page.get("GroupedResourceCounts", []):
                    types.append({"Type": r["GroupName"], "Count": r["ResourceCount"]})
            # Fall back to the non-grouped total list if grouping returned nothing.
            if not types:
                resp = config.get_aggregate_discovered_resource_counts(
                    ConfigurationAggregatorName=aggregator_name
                )
                # No per-type breakdown available without GroupByKey; record the total.
                types.append({"Type": "ALL", "Count": resp.get("TotalDiscoveredResources", 0)})
        else:
            resp = config.get_discovered_resource_counts()
            types = [
                {"Type": r["resourceType"], "Count": r["count"]}
                for r in resp.get("resourceCounts", [])
            ]
    except ClientError as e:
        print(f"  WARN: Cannot get resource types from Config: {e}")
    return types


def generate_starter_rules(tag_keys, resource_types=None):
    """Generate a starter tagging_rules.json from discovered data.

    Rules are scoped to AWS::* by default. If resource_types are provided, the most
    common discovered types are emitted as comments-free hints via the ResourceType
    of a few targeted rules so the reviewer sees concrete types to narrow to.
    """
    # Filter out aws: system tags
    user_keys = sorted(set(k for k in tag_keys if not k.startswith("aws:") and not k.startswith("lambda:")))

    # Pick the most common discovered resource types (if any) to suggest narrower scoping.
    suggested_types = []
    if resource_types:
        ranked = sorted(
            (t for t in resource_types if isinstance(t, dict) and t.get("Type") not in (None, "ALL")),
            key=lambda t: t.get("Count", 0),
            reverse=True,
        )
        suggested_types = [t["Type"] for t in ranked[:5]]

    rules = []
    for key in user_keys:
        rules.append({
            "ResourceType": "AWS::*",
            "Tag": key,
            "Enabled": False,  # disabled by default — customer reviews and enables
            "Required": True,
            "Values": [],
            "DefaultValue": "",
            "AccountIds": [],
            # Reviewer hint: narrow ResourceType to one of these commonly-seen types if desired.
            "_SuggestedResourceTypes": suggested_types,
        })
    return rules


def csv_safe(value):
    """Neutralize spreadsheet formula injection: account names and tag values come
    from your organization and may start with =, +, - or @, which Excel and
    similar tools would run as a formula when the CSV is opened."""
    text = str(value)
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


def write_csv(report, path):
    """Write a CSV summary of accounts and their tags."""
    import csv
    all_tag_keys = set()
    for acct in report["Accounts"]:
        all_tag_keys.update(acct.get("Tags", {}).keys())
    all_tag_keys = sorted(all_tag_keys)

    with open(path, "w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["AccountId", "AccountName", "Status", "OU"] + all_tag_keys)
        # Build OU lookup
        ou_map = {}
        for ou in report.get("OUTree", []):
            for aid in ou.get("AccountIds", []):
                ou_map[aid] = ou["Name"]
        for acct in report["Accounts"]:
            row = [acct["Id"], acct["Name"], acct["Status"], ou_map.get(acct["Id"], "Root")]
            row += [acct.get("Tags", {}).get(k, "") for k in all_tag_keys]
            writer.writerow([csv_safe(cell) for cell in row])


def main():
    parser = argparse.ArgumentParser(description="AWS Org Discovery for Tagging Dictionary")
    parser.add_argument("--region", default=None, help="AWS Region (default: from your AWS profile or AWS_REGION)")
    parser.add_argument("--profile", default=None, help="AWS profile name")
    parser.add_argument("--output", default="org_discovery_report.json", help="Output JSON path")
    parser.add_argument("--csv", default=None, help="Optional CSV summary path")
    parser.add_argument("--starter-rules", default=None, help="Generate starter tagging_rules.json")
    parser.add_argument("--cross-account-role", default=None,
                        help="Role name to assume into member accounts for tag key discovery")
    parser.add_argument("--aggregator", default=None, help="Config Aggregator name for resource types")
    args = parser.parse_args()

    session = boto3.Session(region_name=args.region, profile_name=args.profile)
    if not session.region_name:
        parser.error("No AWS Region configured. Pass --region or set AWS_REGION / a profile region.")
    args.region = session.region_name
    org_client = session.client("organizations")

    print("Collecting org info...")
    org_info = get_org_info(org_client)

    print("Listing accounts and tags...")
    accounts = get_accounts(org_client)

    print("Building OU tree...")
    roots = org_client.list_roots()["Roots"]
    root_id = roots[0]["Id"] if roots else None
    ou_tree = get_ou_tree(org_client, root_id) if root_id else []

    print("Checking tag policies...")
    tag_policies = get_tag_policies(org_client)

    print("Getting cost allocation tags...")
    ce_client = session.client("ce", region_name="us-east-1")  # CE is global
    cost_tags = get_cost_allocation_tags(ce_client)

    print("Discovering tag keys (management account)...")
    all_tag_keys = get_tag_keys(session, args.region)

    # Cross-account tag discovery
    if args.cross_account_role:
        mgmt_id = org_info.get("MasterAccountId", "")
        for acct in accounts:
            if acct["Id"] != mgmt_id and acct["Status"] == "ACTIVE":
                print(f"  Discovering tag keys in {acct['Id']} ({acct['Name']})...")
                keys = get_tag_keys(session, args.region, acct["Id"], args.cross_account_role)
                all_tag_keys.extend(keys)

    all_tag_keys = sorted(set(all_tag_keys))

    print("Getting resource types from Config...")
    resource_types = get_resource_types_from_config(session, args.region, args.aggregator)

    report = {
        "GeneratedAt": datetime.now(timezone.utc).isoformat(),
        "Region": args.region,
        "Organization": org_info,
        "Accounts": accounts,
        "OUTree": ou_tree,
        "TagPolicies": tag_policies,
        "CostAllocationTags": cost_tags,
        "DiscoveredTagKeys": all_tag_keys,
        "DiscoveredResourceTypes": resource_types,
        "Summary": {
            "TotalAccounts": len(accounts),
            "ActiveAccounts": sum(1 for a in accounts if a["Status"] == "ACTIVE"),
            "AccountsWithTags": sum(1 for a in accounts if a.get("Tags")),
            "TotalOUs": sum(1 for _ in _flatten_ous(ou_tree)),
            "TagPolicyCount": len(tag_policies),
            "UniqueTagKeys": len(all_tag_keys),
            "ResourceTypeCount": len(resource_types),
        },
    }

    with open(args.output, "w") as f:
        json.dump(report, f, indent=2, default=str)
    print(f"\nReport written to {args.output}")

    if args.csv:
        write_csv(report, args.csv)
        print(f"CSV summary written to {args.csv}")

    if args.starter_rules:
        rules = generate_starter_rules(all_tag_keys, resource_types)
        with open(args.starter_rules, "w") as f:
            json.dump(rules, f, indent=2)
        print(f"Starter rules written to {args.starter_rules} ({len(rules)} rules, all disabled)")

    # Print summary
    s = report["Summary"]
    print(f"\n=== Discovery Summary ===")
    print(f"  Accounts: {s['TotalAccounts']} ({s['ActiveAccounts']} active, {s['AccountsWithTags']} with org tags)")
    print(f"  OUs: {s['TotalOUs']}")
    print(f"  Tag policies: {s['TagPolicyCount']}")
    print(f"  Unique tag keys: {s['UniqueTagKeys']}")
    print(f"  Resource types: {s['ResourceTypeCount']}")


def _flatten_ous(ous):
    for ou in ous:
        yield ou
        yield from _flatten_ous(ou.get("Children", []))


if __name__ == "__main__":
    main()
