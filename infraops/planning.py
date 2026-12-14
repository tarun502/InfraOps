"""Constrain recommendations and turn them into reviewable allocations."""

from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class Workload(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)

    name: str = Field(min_length=1, max_length=64, pattern=r'^[A-Za-z0-9][A-Za-z0-9 _-]*$')
    vcpus: int = Field(ge=1, le=512)
    memory_gib: float = Field(gt=0, le=16384)
    quantity: int = Field(default=1, ge=1, le=100)


class RunRequest(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)

    module: str = Field(default='examples/compute', min_length=1, max_length=240)
    region: str = Field(default='uksouth', pattern=r'^[a-z][a-z0-9]{1,39}$')
    mode: Literal['mock', 'live'] = 'mock'
    advisor: Literal['rules', 'ollama'] = 'rules'
    validation: Literal['static', 'terraform'] = 'static'
    budget_usd: Decimal | None = Field(default=None, gt=0, le=100000000, decimal_places=2)
    workloads: list[Workload] = Field(min_length=1, max_length=20)

    @model_validator(mode='after')
    def check_request(self):
        if len({workload.name.casefold() for workload in self.workloads}) != len(self.workloads):
            raise ValueError('Workload names must be unique')
        if self.mode == 'live' and self.validation != 'terraform':
            raise ValueError('Live mode requires Terraform CLI validation')
        if self.mode == 'live' and self.budget_usd is not None:
            raise ValueError('Live catalog pricing is unavailable. Omit budget_usd for live runs.')
        return self


class Sku(BaseModel):
    name: str
    vcpus: int
    memory_gib: float
    hourly_usd: Decimal | None = None

    def monthly(self, quantity: int) -> Decimal | None:
        if self.hourly_usd is None:
            return None
        return (self.hourly_usd * 730 * quantity).quantize(Decimal('0.01'))


def mock_catalog(region: str) -> list[Sku]:
    regions = {'uksouth', 'eastus', 'westeurope'}
    if region not in regions:
        raise ValueError(f'Mock catalog supports: {", ".join(sorted(regions))}')
    return [Sku(name=name, vcpus=cpu, memory_gib=memory, hourly_usd=Decimal(price))
            for name, cpu, memory, price in [
                ('Standard_B2s', 2, 4, '0.050'), ('Standard_B2ms', 2, 8, '0.093'),
                ('Standard_D2s_v5', 2, 8, '0.110'), ('Standard_D4s_v5', 4, 16, '0.220'),
                ('Standard_D8s_v5', 8, 32, '0.440'), ('Standard_E8s_v5', 8, 64, '0.565'),
                ('Standard_D16s_v5', 16, 64, '0.880'), ('Standard_E16s_v5', 16, 128, '1.130')]]


def eligible_skus(request: RunRequest, catalog: list[Sku]) -> dict[str, list[Sku]]:
    options = {}
    for item in request.workloads:
        suitable = [sku for sku in catalog if sku.vcpus >= item.vcpus and sku.memory_gib >= item.memory_gib]
        if not suitable:
            raise ValueError(f'No eligible SKU for {item.name} in {request.region}')
        suitable.sort(key=lambda sku: (sku.hourly_usd is None, sku.hourly_usd or Decimal(0),
                                      sku.vcpus, sku.memory_gib, sku.name))
        options[item.name] = suitable[:5]
    return options


def allocate(request: RunRequest, options: dict[str, list[Sku]], preferences: dict[str, str]) -> dict:
    remaining = request.budget_usd
    minimums = {}
    if remaining is not None:
        for workload in request.workloads:
            minimum = options[workload.name][0].monthly(workload.quantity)
            if minimum is None:
                raise ValueError('The catalog has no pricing to verify this budget')
            minimums[workload.name] = minimum
        if sum(minimums.values()) > remaining:
            raise ValueError('No allocation satisfies the monthly USD budget')

    allocations = []
    for workload in request.workloads:
        candidates = options[workload.name]
        preferred = preferences.get(workload.name)
        sku = next((item for item in candidates if item.name == preferred), candidates[0])
        cost = sku.monthly(workload.quantity)
        if remaining is not None:
            minimum = minimums.pop(workload.name)
            if cost is None or cost + sum(minimums.values()) > remaining:
                sku = candidates[0]
                cost = minimum
            remaining -= cost
        allocations.append({'workload': workload.name, 'sku': sku.name, 'region': request.region,
                            'quantity': workload.quantity, 'vcpus_per_vm': sku.vcpus,
                            'memory_gib_per_vm': sku.memory_gib,
                            'monthly_usd': str(cost) if cost is not None else None})
    costs = [item['monthly_usd'] for item in allocations]
    return {'allocations': allocations,
            'monthly_usd': None if None in costs else str(sum(Decimal(value) for value in costs)),
            'pricing': 'mock VM compute estimate' if request.mode == 'mock' else 'unavailable'}
