# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""
Tests for the remediation script embedded in the SSM Automation document in template.yaml.

The SSM Automation document embeds a Python script under `Script: |`. These tests
extract that script from the YAML text (no pyyaml dependency), load it as an isolated
module from a temporary file, and exercise the dictionary-driven remediation logic:
  - get_required_tags_from_dictionary: wildcard expansion, Enabled/Required/DefaultValue
    gating, and ProjectFilter handling.
  - set_required_tags_handler: only-missing-tags computation and success/failure paths.
"""

import importlib.util
import os
import re
import sys
import tempfile
import textwrap
from unittest.mock import MagicMock, patch

import pytest

REPO_ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
SSM_DOC = os.path.join(REPO_ROOT, "template.yaml")


def _extract_embedded_script(yaml_path):
    """Pull the Python under the `Script: |` block out of the CloudFormation YAML by text.

    Avoids a pyyaml dependency. Finds the `Script: |` line, then captures the
    following block that is indented deeper than the `Script:` key, and dedents it.
    """
    with open(yaml_path) as f:
        lines = f.readlines()

    start = None
    script_indent = None
    for i, line in enumerate(lines):
        m = re.match(r"^(\s*)Script:\s*\|\s*$", line)
        if m:
            script_indent = len(m.group(1))
            start = i + 1
            break
    if start is None:
        raise AssertionError("Could not find `Script: |` block in template.yaml")

    body = []
    for line in lines[start:]:
        if line.strip() == "":
            body.append("\n")
            continue
        indent = len(line) - len(line.lstrip())
        if indent <= script_indent:
            break  # dedented back out of the Script block
        body.append(line)

    return textwrap.dedent("".join(body))


def _load_script_namespace():
    """Load the embedded script as a module and return its namespace. boto3 is left
    as-is here: individual tests inject a fake `boto3` into the namespace so the
    functions (which reference the module-global `boto3`) use the fake. The script
    comes from this repository's own template.yaml, never from external input."""
    script = _extract_embedded_script(SSM_DOC)
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "ssm_embedded.py")
        with open(path, "w") as f:
            f.write(script)
        spec = importlib.util.spec_from_file_location("ssm_embedded", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module.__dict__


class _FakeBoto3:
    """Minimal stand-in for the boto3 module used by the embedded script."""
    def __init__(self, table=None, client=None):
        self._table = table
        self._client = client

    def resource(self, name):
        res = MagicMock()
        res.Table.return_value = self._table
        return res

    def client(self, name):
        return self._client


@pytest.fixture
def script_ns():
    """Fresh namespace per test — tests mutate it (injecting fakes), so isolate them."""
    return _load_script_namespace()


# --- Sanity: the script extracts and defines the expected functions ---

class TestEmbeddedScriptStructure:
    def test_functions_defined(self, script_ns):
        for fn in ("get_resource_info", "get_required_tags_from_dictionary",
                   "get_existing_tags", "set_required_tags_handler"):
            assert fn in script_ns, f"{fn} missing from embedded script"
            assert callable(script_ns[fn])

    def test_no_hardcoded_required_tags_param(self):
        """Remediation must read the live dictionary, not a static RequiredTags map."""
        script = _extract_embedded_script(SSM_DOC)
        assert "RequiredTags" not in script
        assert "TagDictionaryTable" in script


# --- get_required_tags_from_dictionary ---

class TestGetRequiredTagsFromDictionary:
    def test_wildcard_expansion_and_defaultvalue_gating(self, script_ns):
        get_required = script_ns["get_required_tags_from_dictionary"]

        table = MagicMock()
        table.query.side_effect = [
            {"Items": [
                {"Tag": "CostCenter", "Enabled": True, "Required": True, "DefaultValue": "CC-0000"},
            ]},
            {"Items": [
                {"Tag": "Environment", "Enabled": True, "Required": True, "DefaultValue": "Development"},
            ]},
            {"Items": [
                {"Tag": "Ignored1", "Enabled": False, "Required": True, "DefaultValue": "x"},
                {"Tag": "Ignored2", "Enabled": True, "Required": False, "DefaultValue": "y"},
                {"Tag": "NoDefault", "Enabled": True, "Required": True},  # no DefaultValue -> skipped
            ]},
        ]
        script_ns["boto3"] = _FakeBoto3(table=table)
        result = get_required("my-table", "AWS::EC2::Instance", existing_tags={})

        assert result == {"CostCenter": "CC-0000", "Environment": "Development"}
        assert table.query.call_count == 3  # 3 wildcard keys

    def test_projectfilter_excludes_non_matching_project(self, script_ns):
        get_required = script_ns["get_required_tags_from_dictionary"]
        table = MagicMock()
        # AWS::S3::Bucket expands to 3 keys: AWS::*, AWS::S3::*, AWS::S3::Bucket
        table.query.side_effect = [
            {"Items": [
                {"Tag": "PCI", "Enabled": True, "Required": True, "DefaultValue": "true",
                 "ProjectFilter": ["PaymentService"]},
            ]},
            {"Items": []},
            {"Items": []},
        ]
        script_ns["boto3"] = _FakeBoto3(table=table)
        result = get_required("my-table", "AWS::S3::Bucket",
                              existing_tags={"Project": "OtherApp"})
        assert result == {}

    def test_projectfilter_includes_matching_project(self, script_ns):
        get_required = script_ns["get_required_tags_from_dictionary"]
        table = MagicMock()
        table.query.side_effect = [
            {"Items": [
                {"Tag": "PCI", "Enabled": True, "Required": True, "DefaultValue": "true",
                 "ProjectFilter": ["PaymentService"]},
            ]},
            {"Items": []},
            {"Items": []},
        ]
        script_ns["boto3"] = _FakeBoto3(table=table)
        result = get_required("my-table", "AWS::S3::Bucket",
                              existing_tags={"Project": "PaymentService"})
        assert result == {"PCI": "true"}


# --- set_required_tags_handler ---

class TestSetRequiredTagsHandler:
    def test_applies_only_missing_tags(self, script_ns):
        handler = script_ns["set_required_tags_handler"]
        tagging_client = MagicMock()
        tagging_client.tag_resources.return_value = {}  # no failures
        script_ns["boto3"] = _FakeBoto3(client=tagging_client)
        script_ns["get_resource_info"] = lambda cr, rid: ("arn:aws:s3:::b", "AWS::S3::Bucket")
        script_ns["get_existing_tags"] = lambda arn: {"CostCenter": "CC-1234"}  # already present
        script_ns["get_required_tags_from_dictionary"] = lambda t, rt, et: {
            "CostCenter": "CC-0000", "Environment": "Development"}

        result = handler(
            {"TagDictionaryTable": "t", "ConfigRule": "r", "ResourceIds": ["b"]}, None)

        tagging_client.tag_resources.assert_called_once()
        _, kwargs = tagging_client.tag_resources.call_args
        assert kwargs["Tags"] == {"Environment": "Development"}  # CostCenter skipped
        assert result["successful_resources"] == ["arn:aws:s3:::b"]
        assert result["failed_resources"] == []

    def test_no_defaultvalue_rules_marks_failed(self, script_ns):
        handler = script_ns["set_required_tags_handler"]
        tagging_client = MagicMock()
        script_ns["boto3"] = _FakeBoto3(client=tagging_client)
        script_ns["get_resource_info"] = lambda cr, rid: ("arn:aws:s3:::b", "AWS::S3::Bucket")
        script_ns["get_existing_tags"] = lambda arn: {}
        script_ns["get_required_tags_from_dictionary"] = lambda t, rt, et: {}  # nothing remediable

        result = handler(
            {"TagDictionaryTable": "t", "ConfigRule": "r", "ResourceIds": ["b"]}, None)
        tagging_client.tag_resources.assert_not_called()
        assert result["successful_resources"] == []
        assert len(result["failed_resources"]) == 1

    def test_all_tags_present_is_success_without_tagging(self, script_ns):
        handler = script_ns["set_required_tags_handler"]
        tagging_client = MagicMock()
        script_ns["boto3"] = _FakeBoto3(client=tagging_client)
        script_ns["get_resource_info"] = lambda cr, rid: ("arn:aws:s3:::b", "AWS::S3::Bucket")
        script_ns["get_existing_tags"] = lambda arn: {"CostCenter": "CC-1234"}
        script_ns["get_required_tags_from_dictionary"] = lambda t, rt, et: {"CostCenter": "CC-0000"}

        result = handler(
            {"TagDictionaryTable": "t", "ConfigRule": "r", "ResourceIds": ["b"]}, None)
        tagging_client.tag_resources.assert_not_called()
        assert result["successful_resources"] == ["arn:aws:s3:::b"]

    def test_arn_not_found_marks_failed(self, script_ns):
        handler = script_ns["set_required_tags_handler"]
        tagging_client = MagicMock()
        script_ns["boto3"] = _FakeBoto3(client=tagging_client)
        script_ns["get_resource_info"] = lambda cr, rid: (None, None)

        result = handler(
            {"TagDictionaryTable": "t", "ConfigRule": "r", "ResourceIds": ["missing"]}, None)
        tagging_client.tag_resources.assert_not_called()
        assert result["failed_resources"][0]["ResourceId"] == "missing"
