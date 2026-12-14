"""Verify a reviewed allocation and compile a provider-free Terraform build artifact."""

import base64
import hashlib
import hmac
import json
import os
from pathlib import Path
import re


def compile_allocation(encoded, digest, directory):
    raw = base64.b64decode(encoded, validate=True)
    if len(raw) > 60_000 or not hmac.compare_digest(hashlib.sha256(raw).hexdigest(), digest):
        raise ValueError('The allocation payload does not match the approved SHA-256.')
    manifest = json.loads(raw)
    if manifest['schema_version'] != 1 or not re.fullmatch(r'[a-f0-9]{32}', manifest['run_id']):
        raise ValueError('Unrecognized allocation manifest.')
    machines = manifest['virtual_machines']
    if not machines:
        raise ValueError('The allocation must contain at least one virtual machine.')
    resources = {}
    for machine in machines:
        name = machine['name']
        terraform_name = f'vm_{name}'
        if not re.fullmatch(r'[a-z0-9][a-z0-9-]{0,14}', name) or terraform_name in resources:
            raise ValueError('Invalid or duplicate generated virtual machine name.')
        if machine['resource_type'] != 'Microsoft.Compute/virtualMachines':
            raise ValueError('Unsupported allocation resource type.')
        if not re.fullmatch(r'[A-Za-z0-9_-]+', machine['sku']) or not re.fullmatch(r'[a-z0-9]+', machine['region']):
            raise ValueError('Invalid Azure SKU or region.')
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9 _-]*', machine['workload']):
            raise ValueError('Invalid workload name.')
        if not (machine['vcpus'] > 0 and machine['memory_gib'] > 0):
            raise ValueError('Invalid virtual machine capacity.')
        # Built-in terraform_data validates the compiled allocation without an Azure provider.
        resources[terraform_name] = {'input': machine}
    directory.mkdir(parents=True, exist_ok=True)
    (directory / 'approved-allocation.json').write_bytes(raw)
    module = directory / 'terraform'
    module.mkdir(exist_ok=True)
    (module / 'main.tf.json').write_text(json.dumps({'resource': {'terraform_data': resources}}, indent=2), encoding='utf-8')


if __name__ == '__main__':
    compile_allocation(os.environ['ALLOCATION_BASE64'], os.environ['ALLOCATION_SHA256'], Path(os.environ['OUTPUT_DIR']))
