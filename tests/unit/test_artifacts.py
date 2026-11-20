# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""
Tests for the repository artifacts:
  - template.yaml: structural assertions (no CloudFormation or pyyaml dependency)
    for the dictionary-driven remediation, IAM scoping, parameters and Config aggregator.
  - StackSet templates: parameters and role naming stay consistent with template.yaml.
  - tagging_rules.json: example schema validity.
  - No account-specific or internal values are present in shipped files.
"""

import json
import os
import re

import pytest

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
TEMPLATE = os.path.join(REPO_ROOT, "template.yaml")
TAGGING_RULES = os.path.join(REPO_ROOT, "tagging_rules.json")
STACKSET_RULE = os.path.join(REPO_ROOT, "stackset_config_rule.yml")
STACKSET_ROLE = os.path.join(REPO_ROOT, "stackset_config_rule_execution_role.yml")


# ---------------------------------------------------------------------------
# template.yaml
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def template_text():
    with open(TEMPLATE) as f:
        return f.read()


class TestTemplateRemediationParam:
    def test_passes_dictionary_table_not_static_map(self, template_text):
        # New: remediation is handed the live table
        assert "TagDictionaryTable:" in template_text
        assert "!Ref TagDictionaryTable" in template_text
        # Old static behavior removed
        assert "RequiredTags:" not in template_text
        assert "Application\\\": \\\"TaggingDict" not in template_text


class TestTemplateDynamoReadPolicy:
    def test_remediation_role_can_read_dictionary(self, template_text):
        assert "dynamoDBReadTagDictionary" in template_text
        assert "dynamodb:Query" in template_text
        assert "dynamodb:GetItem" in template_text
        # scoped to the table ARN (least privilege), not "*"
        assert "!GetAtt TagDictionaryTable.Arn" in template_text


class TestTemplateConfigAggregator:
    def test_aggregator_resource_present(self, template_text):
        assert "ConfigAggregator:" in template_text
        assert "AWS::Config::ConfigurationAggregator" in template_text

    def test_aggregator_uses_org_source(self, template_text):
        # Documents the known constraint: it uses OrganizationAggregationSource,
        # which only deploys in an Org management / delegated-admin account.
        assert "OrganizationAggregationSource" in template_text

    def test_aggregator_is_conditional(self, template_text):
        """The aggregator must be gated so the stack deploys cleanly in any account."""
        assert "Condition: ShouldCreateAggregator" in template_text
        assert "ShouldCreateAggregator: !Equals [!Ref CreateConfigAggregator" in template_text

    def test_create_aggregator_defaults_off(self, template_text):
        """CreateConfigAggregator must default to "false" so out-of-the-box deploys
        don't fail in a standalone (non-management) account."""
        # Find the CreateConfigAggregator parameter block and assert its default.
        m = re.search(r"CreateConfigAggregator:(.*?)(?:\n  \w|\nConditions:)", template_text, re.S)
        assert m, "CreateConfigAggregator parameter not found"
        block = m.group(1)
        assert 'Default: "false"' in block
        assert '"true"' in block and '"false"' in block  # AllowedValues

    def test_aggregator_name_is_parameterized(self, template_text):
        """Aggregator name should be a parameter to avoid collisions, not hardcoded."""
        assert "ConfigAggregatorName:" in template_text
        assert "!Ref ConfigAggregatorName" in template_text


# ---------------------------------------------------------------------------
# Shared schema validation for rule files
# ---------------------------------------------------------------------------

REQUIRED_FIELDS = {"ResourceType", "Tag", "Enabled", "Required"}


def _assert_valid_rule(rule, idx):
    missing = REQUIRED_FIELDS - rule.keys()
    assert not missing, f"rule {idx} missing fields: {missing}"
    assert rule["ResourceType"].startswith("AWS::"), \
        f"rule {idx} ResourceType must start with AWS:: (got {rule['ResourceType']})"
    assert isinstance(rule["Enabled"], bool), f"rule {idx} Enabled must be bool"
    assert isinstance(rule["Required"], bool), f"rule {idx} Required must be bool"
    if "ValuePattern" in rule:
        re.compile(rule["ValuePattern"])  # raises if invalid regex
    if "Values" in rule:
        assert isinstance(rule["Values"], list), f"rule {idx} Values must be a list"
    if "AccountIds" in rule:
        assert isinstance(rule["AccountIds"], list), f"rule {idx} AccountIds must be a list"


# ---------------------------------------------------------------------------
# tagging_rules.json
# ---------------------------------------------------------------------------

class TestTaggingRules:
    @pytest.fixture(scope="class")
    def rules(self):
        with open(TAGGING_RULES) as f:
            return json.load(f)

    def test_is_nonempty_list(self, rules):
        assert isinstance(rules, list) and len(rules) > 0

    def test_all_rules_valid(self, rules):
        for i, rule in enumerate(rules):
            _assert_valid_rule(rule, i)

    def test_costcenter_regex_compiles_and_matches(self, rules):
        cc = next(r for r in rules if r["Tag"] == "CostCenter")
        assert re.fullmatch(cc["ValuePattern"], "CC-1234")
        assert not re.fullmatch(cc["ValuePattern"], "banana")

    def test_project_rule_has_no_default(self, rules):
        """The teaching case: Project is required but has no DefaultValue,
        so it can't be auto-remediated (needs a human / approval)."""
        proj = next(r for r in rules if r["Tag"] == "Project")
        assert "DefaultValue" not in proj or not proj.get("DefaultValue")

    def test_remediable_rules_have_defaults(self, rules):
        """Environment, CostCenter, team should each carry a DefaultValue."""
        by_tag = {r["Tag"]: r for r in rules}
        for tag in ("Environment", "CostCenter", "team"):
            assert by_tag[tag].get("DefaultValue"), f"{tag} should have a DefaultValue"


# ---------------------------------------------------------------------------
# IAM scoping and naming (no hardcoded or over-broad values)
# ---------------------------------------------------------------------------

class TestTemplateIamAndNaming:
    def test_validation_function_cannot_call_any_sts_action(self, template_text):
        assert "'sts:*'" not in template_text
        assert "sts:AssumeRole" in template_text

    def test_assume_role_is_not_allowed_in_any_account(self, template_text):
        assert "iam::*:role" not in template_text
        assert "iam::${AWS::AccountId}:role/${ExecutionRoleName}" in template_text

    def test_member_roles_are_optional_and_explicit(self, template_text):
        assert "MemberExecutionRoleArns:" in template_text
        assert "HasMemberExecutionRoles" in template_text

    def test_both_dynamodb_tables_are_encrypted(self, template_text):
        assert template_text.count("SSEEnabled: true") == 2

    def test_both_dynamodb_tables_have_point_in_time_recovery(self, template_text):
        assert template_text.count("PointInTimeRecoveryEnabled: true") == 2

    def test_tag_wildcard_is_documented(self, template_text):
        assert "Intentional wildcard" in template_text

    def test_execution_role_name_is_a_parameter(self, template_text):
        assert "ExecutionRoleName:" in template_text
        assert "RoleName: !Ref ExecutionRoleName" in template_text
        assert "RoleName: TaggingDictionaryConfigRuleExecutionRole" not in template_text

    def test_execution_role_does_not_trust_the_account_root(self, template_text):
        assert ":root" not in template_text
        assert "!GetAtt ValidationFunctionRole.Arn" in template_text

    def test_no_full_access_managed_policy(self, template_text):
        assert "FullAccess" not in template_text

    def test_config_permission_is_scoped_to_the_account(self, template_text):
        assert "SourceAccount: !Ref AWS::AccountId" in template_text

    def test_no_environment_specific_cleanup_tag(self, template_text):
        assert "auto-delete" not in template_text

    def test_remediation_document_name_default(self, template_text):
        assert 'Default: "SetRequiredTagsForTaggingDict"' in template_text


class TestStackSetTemplates:
    def test_role_template_uses_parameters(self):
        with open(STACKSET_ROLE) as f:
            text = f.read()
        assert "ValidationFunctionRoleArn:" in text
        assert "RoleName: !Ref ExecutionRoleName" in text
        assert ":root" not in text

    def test_rule_template_uses_role_name_parameter(self):
        with open(STACKSET_RULE) as f:
            text = f.read()
        assert "ExecutionRoleName:" in text
        assert "${ExecutionRoleName}" in text

    def test_default_role_name_matches_main_template(self, template_text):
        default = re.search(r'ExecutionRoleName:\s+Type: String\s+Default: "([^"]+)"', template_text).group(1)
        for path in (STACKSET_RULE, STACKSET_ROLE):
            with open(path) as f:
                assert f'Default: "{default}"' in f.read()


# ---------------------------------------------------------------------------
# Shipped files contain no account-specific values
# ---------------------------------------------------------------------------

SHIPPED_SUFFIXES = (".py", ".yaml", ".yml", ".json", ".md", ".toml", ".example", ".sh")
SKIP_DIRS = {".git", ".aws-sam", ".pytest_cache", "__pycache__", ".venv", "tests"}
SAFE_ACCOUNT_IDS = {"123456789012", "111122223333", "112233445566"}


def _shipped_files():
    for root, dirs, files in os.walk(REPO_ROOT):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for name in files:
            if name.endswith(SHIPPED_SUFFIXES):
                yield os.path.join(root, name)


class TestNoAccountSpecificValues:
    def test_no_real_looking_account_ids(self):
        offenders = []
        for path in _shipped_files():
            with open(path, errors="ignore") as f:
                for n, line in enumerate(f, 1):
                    for m in re.findall(r"(?<![\w-])\d{12}(?![\w-])", line):
                        if m not in SAFE_ACCOUNT_IDS:
                            offenders.append(f"{os.path.relpath(path, REPO_ROOT)}:{n}: {m}")
        assert not offenders, offenders

    def test_no_personal_email_addresses(self):
        pattern = re.compile(r"[\w.+-]+@(amazon|gmail|outlook)\.[a-z.]+", re.I)
        offenders = []
        for path in _shipped_files():
            with open(path, errors="ignore") as f:
                for n, line in enumerate(f, 1):
                    if "opensource-codeofconduct@amazon.com" in line:
                        continue  # standard Amazon Open Source Code of Conduct contact
                    if pattern.search(line):
                        offenders.append(f"{os.path.relpath(path, REPO_ROOT)}:{n}")
        assert not offenders, offenders

    def test_no_hardcoded_default_region(self):
        offenders = []
        for path in _shipped_files():
            if path.endswith("find_untagged.py"):
                continue  # docstring contains an example ARN
            with open(path, errors="ignore") as f:
                if re.search(r'default\s*=\s*"(us|eu|ap)-[a-z]+-\d"', f.read()):
                    offenders.append(os.path.relpath(path, REPO_ROOT))
        assert not offenders, offenders


class TestOrganizationSyncDefaultsOff:
    def test_default_is_false_so_non_organization_accounts_deploy_cleanly(self, template_text):
        assert re.search(r'EnableOrganizationSync:\s+Type: String\s+AllowedValues: \["true", "false"\]\s+Default: "false"', template_text)

    def test_schedule_is_conditional(self, template_text):
        assert "Enabled: !If [ShouldSyncOrganization, true, false]" in template_text


class TestSampleRulesAreSatisfiable:
    def test_every_required_rule_can_be_satisfied(self):
        """A required rule needs a ValuePattern or a non-empty Values list,
        otherwise no tag value could ever make a resource compliant."""
        with open(TAGGING_RULES) as f:
            rules = json.load(f)
        for rule in rules:
            if rule["Required"]:
                assert rule.get("ValuePattern") or rule.get("Values"), rule["Tag"]


class TestAttribution:
    def test_notice_keeps_the_original_mit_notice(self):
        with open(os.path.join(REPO_ROOT, "NOTICE")) as f:
            text = f.read()
        assert "Copyright (c) 2022 gaborsch-aws" in text
        assert "Permission is hereby granted" in text

    def test_license_is_mit_0(self):
        with open(os.path.join(REPO_ROOT, "LICENSE")) as f:
            assert f.readline().strip() == "MIT No Attribution"
