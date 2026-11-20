# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
import json
import os
from datetime import datetime
from typing import Dict, Optional

import boto3

from compliance import Compliance
from config_checker import check_tags
from exceptions import NonCompliantException, NotApplicableException

sts_client = boto3.client('sts')

def check_compliance(configuration_item: Dict, rule_parameters: Dict) -> tuple:
    try:
        check_tags(configuration_item)

        return Compliance.COMPLIANT, None
    except NotApplicableException:
        return Compliance.NOT_APPLICABLE, None
    except NonCompliantException as ex:
        return Compliance.NON_COMPLIANT, str(ex)


def is_tag_change(configuration_item_diff: Optional[Dict]) -> bool:
    """Return True if this change notification is for a brand-new resource
    (it must always be checked, even when it carries no tags) or if the diff
    shows a tag was added, removed, or edited.

    Returns False only when the resource already existed AND the diff shows
    no tag-related change — e.g. an instance resize, stop/start, or a volume
    attach/detach on a resource that was already evaluated before.

    AWS Config describes a newly recorded resource with a diff whose
    ``changeType`` is ``CREATE``. An untagged new resource has no ``Tags``
    entries in ``changedProperties``, so the change type must be checked first.
    """
    if configuration_item_diff is None:
        # No diff at all: nothing to compare against, so always check it.
        return True

    if configuration_item_diff.get("changeType") == "CREATE":
        # First configuration item for this resource (for example a fresh
        # launch), tagged or not.
        return True

    changed_properties = configuration_item_diff.get("changedProperties", {})
    return any(key.startswith("Tags") for key in changed_properties)


def lambda_handler(event: dict, context):
    invoking_event = json.loads(event.get("invokingEvent", "{}"))
    rule_parameters = json.loads(event.get("ruleParameters", "{}"))
    execution_role = rule_parameters.get("ExecutionRole", None)
    result_token = event.get("resultToken")
    configuration_item = invoking_event.get("configurationItem")
    aws_account_id = configuration_item.get('awsAccountId', None)
    execution_id = context.aws_request_id if context else 'None'

    # Log identifiers only. Never log credentials, tokens or the full configuration item.
    print(f'start = {datetime.now()}')
    print(f'{aws_account_id = }')
    print(f"{execution_role = }")
    print(f"{execution_id = }")
    print(f'resource_type = {configuration_item.get("resourceType")}')
    print(f'resource_id = {configuration_item.get("resourceId")}')

    configuration_item_diff = invoking_event.get("configurationItemDiff")
    if is_tag_change(configuration_item_diff):
        compliance, annotation = check_compliance(
            configuration_item, rule_parameters
        )
    else:
        # Existing resource changed, but not its tags (e.g. resize,
        # stop/start, volume attach) — skip the DynamoDB/tag lookup entirely.
        compliance, annotation = Compliance.NOT_APPLICABLE, None
        print("skipped tag check: non-tag change on existing resource")
    print(f"{compliance = }, {annotation = }")

    assumed_role_object = sts_client.assume_role(
        RoleArn=execution_role,
        RoleSessionName=execution_id
    )
    credentials = assumed_role_object['Credentials']

    config = boto3.client("config",
                          aws_access_key_id=credentials['AccessKeyId'],
                          aws_secret_access_key=credentials['SecretAccessKey'],
                          aws_session_token=credentials['SessionToken'],)
    response = config.put_evaluations(
        Evaluations=[
            {
                "ComplianceResourceType": configuration_item["resourceType"],
                "ComplianceResourceId": configuration_item["resourceId"],
                "ComplianceType": compliance.value,
                "Annotation": annotation if annotation else "Compliant",
                "OrderingTimestamp": configuration_item["configurationItemCaptureTime"],
            },
        ],
        ResultToken=result_token,
    )
    print(f'{response = }')
    print(f'end = {datetime.now()}')


if __name__ == "__main__":
    with open("events/event.json", "r") as fp:
        event_content = json.load(fp)

    lambda_handler(event_content, None)
