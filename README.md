# Sample Centralized Tagging Controls

A sample that keeps your AWS resource tags consistent by treating the tagging policy as **data**. You describe the tags you require in a DynamoDB table (the *tagging dictionary*). An AWS Config rule backed by an AWS Lambda function reads the table to flag non-compliant resources, and an AWS Systems Manager Automation document applies default tag values where the dictionary defines them. You change the policy by editing table items, with no redeployment.

## Architecture

1. **Dictionary:** the `TagDictionaryTable` DynamoDB table holds one item per rule (resource type + tag key).
2. **Detection:** an AWS Config custom rule invokes `ValidationFunction` when an EC2 instance, EBS volume or security group is created or changed. The function reads the dictionary and reports `COMPLIANT`, `NON_COMPLIANT` or `NOT_APPLICABLE` back to AWS Config. Changes that do not touch tags on an already evaluated resource (for example a resize) are skipped.
3. **Remediation:** a Config remediation configuration points at an SSM Automation document. It adds missing tags that have a `DefaultValue` in the dictionary and never overwrites existing tags. Remediation is **manual**: you start it from the AWS Config console, which gives you an approval step. Rules without a `DefaultValue` need a person to choose the value.
4. **Organization inventory (optional):** `FetchOrgFunction` copies your AWS Organizations accounts into `OrganizationTable` every 4 hours. It is off by default (see [Parameters](#parameters)).

## Prerequisites

1. [AWS CLI](https://docs.aws.amazon.com/cli/latest/userguide/getting-started-install.html) installed and configured with credentials for the target account and Region.
2. [AWS SAM CLI](https://docs.aws.amazon.com/serverless-application-model/latest/developerguide/serverless-sam-cli-install.html) installed.
3. Python 3.12 (used by the Lambda runtime and the tests).
4. **AWS Config enabled** in the target account and Region, recording at least EC2 instances, EBS volumes and security groups. Without a Config recorder, the rule never evaluates anything.
5. IAM permissions to create IAM roles, Lambda functions, DynamoDB tables, SSM documents and Config resources. The template creates a **named IAM role**, so the deploy needs `CAPABILITY_NAMED_IAM`.

## Deploy

Choose a stack name. The commands in this README use it through the `STACK_NAME` variable, so you can pick any name you like:

```bash
export STACK_NAME=tagging-dict   # any name you like
sam build
sam deploy --guided --stack-name $STACK_NAME
```

Accept `CAPABILITY_IAM` and `CAPABILITY_NAMED_IAM` when prompted. To avoid the prompts on later deployments, copy the example configuration, set `stack_name` to your stack name, and adjust the other values:

```bash
cp samconfig.toml.example samconfig.toml   # samconfig.toml is gitignored
sam build && sam deploy
```

`samconfig.toml.example` contains no credentials. The account and Region come from your active AWS credentials and profile (set `region` in the file to override).

### Parameters

| Parameter | Default | Purpose |
|---|---|---|
| `RemediationDocumentName` | `SetRequiredTagsForTaggingDict` | Name of the SSM Automation document. Document names are unique per account and Region, so change it if you deploy the stack twice there. |
| `ExecutionRoleName` | `TaggingDictionaryConfigRuleExecutionRole` | Name of the IAM role used to report evaluations and to run remediation. Change it to deploy the stack twice in one account. Use the same value in the StackSet templates. |
| `CreateConfigAggregator` | `false` | Creates an organization-wide Config aggregator. Set to `true` only in the Organizations management account or a Config delegated administrator. See [Aggregator](#reusing-or-creating-an-aggregator). |
| `ConfigAggregatorName` | `TaggingDictAggregator` | Name of the aggregator to create. |
| `MemberExecutionRoleArns` | empty | Multi-account only. Comma-separated ARNs of the execution roles in your member accounts, for example `arn:aws:iam::111122223333:role/TaggingDictionaryConfigRuleExecutionRole`. The validation function may assume only these roles and the role in its own account. |
| `EnableOrganizationSync` | `false` | Runs `FetchOrgFunction` every 4 hours. Set to `true` only in the Organizations management account or a delegated administrator. |

## Load your first rules

1. Find the generated table name:

   ```bash
   aws cloudformation describe-stack-resource \
     --stack-name $STACK_NAME \
     --logical-resource-id TagDictionaryTable \
     --query 'StackResourceDetail.PhysicalResourceId' --output text
   ```

2. Review `tagging_rules.json`. It is an example set of four rules, so change the values to match your own policy. Preview it, then load it:

   ```bash
   python3 scripts/load_rules.py --table <TABLE_NAME> --rules tagging_rules.json --dry-run
   python3 scripts/load_rules.py --table <TABLE_NAME> --rules tagging_rules.json
   ```

   Use `--region <region>` and `--profile <profile>` if they differ from your defaults.

3. Create an EC2 security group **without tags**. After AWS Config records it (this can take a few minutes), it appears as non-compliant in the AWS Config console.
4. In the AWS Config console, open the rule, select the non-compliant resource and choose **Remediate**. Tags that have a `DefaultValue` are added.

You can also create items by hand: open the table in the DynamoDB console, choose **Explore table items** > **Create item**, switch to **JSON view**, turn off **View DynamoDB JSON**, and paste a rule such as:

```json
{
  "ResourceType": "AWS::EC2::*",
  "Tag": "MyTag1",
  "Enabled": true,
  "Required": true,
  "ValuePattern": "[A-Z][a-z]",
  "Values": [],
  "AccountIds": []
}
```

## Rules

The table key is `ResourceType` (partition key) plus `Tag` (sort key). Each item supports these fields:

| Field | Required | Description |
|---|---|---|
| `ResourceType` | yes | Resource type in CloudFormation notation. A trailing `*` is a wildcard: `AWS::*` (all resources), `AWS::EC2::*` (all EC2 resources) or `AWS::EC2::Instance` (instances only). |
| `Tag` | yes | The tag key the rule applies to. |
| `Enabled` | yes | The rule applies only if `true`. |
| `Required` | yes | If `true`, the tag must be present and valid. If `false`, the tag is optional but is validated when present. |
| `ValuePattern` | no | A regular expression. The tag value must match it completely. |
| `Values` | no | A list of allowed values. Used when no `ValuePattern` is set. An empty or missing list allows no value, so to require a tag with any value use a pattern such as `^.+$`. |
| `AccountIds` | no | Apply the rule only to these 12-digit account IDs. An empty list means all accounts. |
| `DefaultValue` | no | Value that remediation applies when the tag is missing. Without it the rule is detected but not auto-remediated. |
| `ProjectFilter` | no | Apply the rule (and its default) only to resources whose `Project` tag is in this list. |

### Updating the dictionary

Edit `tagging_rules.json` and run `scripts/load_rules.py` again (use `--dry-run` first). The change takes effect at the next Config evaluation, with no Lambda redeployment, because the function reads the table on each invocation.

`load_rules.py` only adds or overwrites items, keyed on `(ResourceType, Tag)`. It never deletes. To retire a rule, set `"Enabled": false` and reload, or delete the item in DynamoDB.

## Helper scripts

| Script | Purpose |
|---|---|
| `scripts/load_rules.py` | Validate a rules file and write it to the dictionary table. |
| `scripts/find_untagged.py` | List resources in the current account and Region that break the dictionary rules (`--table`, optional `--csv`). |
| `scripts/tag_untagged.py` | Apply `DefaultValue` tags to untagged resources (reads `aws resourcegroupstaggingapi get-resources` output from stdin; supports `--dry-run`). |
| `scripts/org_discovery.py` | Inventory your AWS Organization (accounts, tags, tag policies, resource types) to help design a tagging strategy. It can write a starter rules file with `--starter-rules`. The output files contain account IDs and emails, so the repository ignores them. Do not commit them. |

All scripts take `--region` and `--profile`. Without them they use your AWS defaults.

## Multi-account deployment

To evaluate resources in other accounts, keep the main stack in one central account and deploy two StackSets to the member accounts. Deploy the main stack first, because the StackSets need two of its outputs.

1. **Central account:** deploy the main stack as above, passing the execution role ARN of every member account in `MemberExecutionRoleArns` (the roles do not need to exist yet; you can also update the stack later). The parameter holds about 100 ARNs at most, so for larger organizations split the accounts across several stacks. Note the stack outputs `ValidationFunctionArn` and `ValidationFunctionIamRole`.
2. **Allow Config in each member account to invoke the function.** The function accepts invocations only from AWS Config in the central account unless you add permissions. For every member account `<MEMBER_ACCOUNT_ID>`, run this in the central account:

   ```bash
   aws lambda add-permission \
     --function-name <ValidationFunctionName> \
     --statement-id config-<MEMBER_ACCOUNT_ID> \
     --action lambda:InvokeFunction \
     --principal config.amazonaws.com \
     --source-account <MEMBER_ACCOUNT_ID>
   ```

3. **Deploy the execution roles.** In CloudFormation > StackSets, choose **Create StackSet**, keep **Service-managed permissions**, and upload `stackset_config_rule_execution_role.yml`. Set `ValidationFunctionRoleArn` to the `ValidationFunctionIamRole` output. Leave `ExecutionRoleName` at its default unless you changed it in the main stack. Choose the accounts or organizational units and Regions, then submit.
4. **Deploy the Config rule.** Create a second StackSet from `stackset_config_rule.yml`. Set `LambdaArn` to the `ValidationFunctionArn` output and keep `ExecutionRoleName` the same as in the previous step. The rule can only reference a function in the same Region, so deploy the main stack in each Region you want to cover, or limit the StackSet to the Region of the main stack.

The StackSets create the execution role and the Config rule in each member account.

### Reusing or creating an aggregator

An AWS Config aggregator collects Config data from multiple accounts and Regions. If you use AWS Control Tower, you most likely already have one that you can use for compliance reporting.

This solution can create an organization-wide aggregator, but it is **off by default**. An organization aggregator can only be created in the AWS Organizations management account (or a Config delegated administrator) with trusted access enabled. Deploying it anywhere else fails and rolls back the stack.

1. **Reuse an existing aggregator (recommended for production).** Organization-wide aggregation is shared infrastructure. Leave `CreateConfigAggregator` at `false`.
2. **Let this stack create it.** In the management or delegated administrator account, deploy with:

   ```bash
   sam deploy --parameter-overrides CreateConfigAggregator=true ConfigAggregatorName=MyOrgAggregator
   ```

3. **Create it manually.** In the AWS Config console, choose **Aggregators** > **Create aggregator**, allow data replication, choose a name, select accounts or the whole organization and the Regions, and create it.

## Tests

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r tests/requirements.txt
python3 -m pytest tests/unit
```

The unit tests need no AWS credentials. They also check the template for over-broad IAM permissions, hardcoded account IDs and Regions, and internal references.

## Security considerations

- **Remediation changes your resources.** The remediation role can add tags to resources in the account. Review `DefaultValue` entries before starting remediation, and note that tags can drive access control and cost allocation.
- **Least privilege.** The validation function can only assume the execution role in its own account, plus the member roles you list in `MemberExecutionRoleArns`. The execution role trusts only the function's role and AWS Systems Manager Automation in your account. The Config permission for the function is limited to AWS Config in your account.
- **Tagging permissions.** The execution role holds `tag:GetResources` and `tag:TagResources` on `*`, because the Resource Groups Tagging API supports no resource-level permissions. The `ec2:CreateTags` permission is limited to EC2 resources in the account.
- **Encryption and backup.** Both DynamoDB tables are encrypted at rest with the AWS managed key and have point-in-time recovery enabled.
- **Customer managed key (production).** The sample uses the AWS managed key to keep cost and setup low. If your policy requires a customer managed KMS key, create one and set `SSESpecification` on both tables to `SSEEnabled: true`, `SSEType: KMS` and your `KMSMasterKeyId`. Then grant the three roles of this stack (the validation function, the organization function and the execution role) and anyone running the helper scripts `kms:Decrypt`, `kms:Encrypt`, `kms:GenerateDataKey*`, `kms:DescribeKey` and `kms:CreateGrant` on that key, with the condition `kms:ViaService` set to `dynamodb.<region>.amazonaws.com`.
- **Logging.** The function logs resource identifiers only. It does not log credentials or the full configuration item.
- **Review before production.** This is sample code. Review the IAM permissions, encryption, logging and monitoring against your own requirements.

## Cost

You pay for the AWS services this sample uses: AWS Config (configuration items and rule evaluations), AWS Lambda, Amazon DynamoDB (two provisioned tables at 1 read and 1 write capacity unit each, with point-in-time recovery, which adds a small backup storage charge), AWS Systems Manager Automation and Amazon CloudWatch Logs. See the pricing pages of each service. The Config recorder is usually the largest part.

## Cleanup

```bash
sam delete --stack-name $STACK_NAME
```

Delete the StackSets and instances you created in the multi-account setup first. Tags that remediation applied remain on your resources. The aggregator is deleted with the stack only if the stack created it.

## Security

See [CONTRIBUTING](CONTRIBUTING.md#security-issue-notifications) for more information.

## License

This library is licensed under the MIT-0 License. See the [LICENSE](LICENSE) file.

## Acknowledgments

The tagging dictionary concept and the first implementation were created by Gabor Schulz. Mohamed Othman extended it. The original MIT notice is kept in the [NOTICE](NOTICE) file.
