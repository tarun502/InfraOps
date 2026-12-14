"""Optional administrator-owned deterministic Terraform resource policy."""

import os
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field


class Policy(BaseModel):
    model_config = ConfigDict(extra='forbid')
    denied_resource_types: set[str] = Field(default_factory=set)
    allowed_regions: set[str] | None = None


def assess(region, inventory):
    configured = os.getenv('INFRA_POLICY_FILE')
    if not configured:
        return {'configured': False, 'passed': True, 'violations': []}
    try:
        policy = Policy.model_validate_json(Path(configured).read_text(encoding='utf-8-sig'))
    except (OSError, ValueError) as exc:
        raise ValueError('The configured InfraOps policy file could not be loaded') from exc
    violations = []
    if policy.allowed_regions is not None and region not in policy.allowed_regions:
        violations.append(f'Region {region} is outside the allowed regions.')
    for module in inventory:
        for address, resource in module['resources'].items():
            if resource['type'] in policy.denied_resource_types:
                violations.append(f"{module['path']}: {address} is denied by policy.")
    return {'configured': True, 'passed': not violations, 'violations': violations}
