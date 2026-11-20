# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
import os
from typing import Dict, Optional

import boto3


org = boto3.client('organizations')
accounts_paginator = org.get_paginator('list_accounts_for_parent')
ou_paginator = org.get_paginator('list_organizational_units_for_parent')

dynamodb = boto3.resource('dynamodb')
org_table = dynamodb.Table(os.environ.get('TABLE_NAME'))

def get_accounts(parent_id: str, ou: Optional[Dict] = None):
    accounts = []

    for page in accounts_paginator.paginate(ParentId=parent_id):
        for acc in page['Accounts']:
            acc['ParentId'] = parent_id
            if ou:
                acc['Parent'] = ou
            else:
                acc['Parent'] = None
        accounts += page['Accounts']

    for page in ou_paginator.paginate(ParentId=parent_id):
        for ou in page['OrganizationalUnits']:
            accounts += get_accounts(ou['Id'], ou=ou)
    return accounts


def save_to_dynamodb(account: Dict):
    response = org_table.put_item(
        Item={
            'AccountId': account['Id'],
            'AccountArn': account['Arn'],
            'Email': account['Email'],
            'Name': account['Name'],
            'Status': account['Status'],
            'ParentId': account['ParentId'],
            'Parent': account['Parent']
        }
    )
    print(f'{account["Id"]}: {response}')


def lambda_handler(event: Dict, context):
    response = org.list_roots()
    root_id = response["Roots"][0]["Id"]

    accounts = get_accounts(parent_id=root_id)
    for account in accounts:
        save_to_dynamodb(account=account)
    pass


if __name__ == "__main__":
    lambda_handler({}, None)
