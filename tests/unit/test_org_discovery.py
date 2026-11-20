# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
import csv
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', '..', 'scripts'))

from org_discovery import csv_safe, write_csv


class TestCsvSafe:
    def test_formula_prefixes_are_neutralized(self):
        for value in ("=SUM(A1)", "+1", "-1", "@cmd", "\tx"):
            assert csv_safe(value).startswith("'")

    def test_normal_values_are_unchanged(self):
        assert csv_safe("My Account") == "My Account"
        assert csv_safe("") == ""
        assert csv_safe(123) == "123"


class TestWriteCsv:
    def test_account_name_and_tag_values_cannot_start_a_formula(self, tmp_path):
        report = {
            "Accounts": [{"Id": "111122223333", "Name": "=HYPERLINK(\"http://x\")", "Status": "ACTIVE",
                          "Tags": {"Owner": "@evil"}}],
            "OUTree": [],
        }
        path = tmp_path / "out.csv"
        write_csv(report, str(path))
        rows = list(csv.reader(open(path)))
        assert rows[1][1].startswith("'=")
        assert rows[1][4].startswith("'@")
