# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
from dataclasses import dataclass
from typing import List, Optional


@dataclass
class TagRule:
    ResourceType: str
    Tag: str
    Required: bool
    ValuePattern: Optional[str] = None
    Values: Optional[List[str]] = None
    AccountIds: Optional[List[str]] = None
    Enabled: bool = True
    DefaultValue: Optional[str] = None
    ProjectFilter: Optional[List[str]] = None
