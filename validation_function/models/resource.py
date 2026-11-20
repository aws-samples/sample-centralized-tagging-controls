# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
from dataclasses import dataclass
from typing import Dict


@dataclass
class Resource:
    ResourceType: str
    ResourceId: str
    Arn: str
    Tags: Dict[str, str]
