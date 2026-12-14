"""Freeze a reviewed allocation and submit it to the verified validation pipeline."""

import base64
import hashlib
import json
import re


def allocation_manifest(run):
    if run['status'] != 'succeeded' or not run['result'].get('allocation'):
        raise ValueError('Wait for a successful allocation and validation before requesting a build.')
    result = run['result']
    machines = []
    for item in result['allocation']['allocations']:
        prefix = re.sub(r'[^a-z0-9]', '', item['workload'].lower())[:5]
        for _ in range(item['quantity']):
            name = f'{prefix}-{run["id"][:4]}-{len(machines) + 1:04d}'
            machines.append({'name': name, 'resource_type': 'Microsoft.Compute/virtualMachines',
                             'workload': item['workload'], 'sku': item['sku'], 'region': item['region'],
                             'vcpus': item['vcpus_per_vm'], 'memory_gib': item['memory_gib_per_vm']})
    return {'schema_version': 1, 'run_id': run['id'], 'module': result['inventory'][0]['path'],
            'mode': run['request']['mode'], 'virtual_machines': machines,
            'allocations': result['allocation']['allocations'], 'monthly_usd': result['allocation']['monthly_usd'],
            'terraform_resources': [{'module': module['path'], 'address': resource}
                                    for module in result['inventory'] for resource in module['resources']]}


def manifest_bytes(manifest):
    return json.dumps(manifest, sort_keys=True, ensure_ascii=True, separators=(',', ':'), allow_nan=False).encode('utf-8')


def prepare_build(run, target):
    manifest = allocation_manifest(run)
    payload = manifest_bytes(manifest)
    if len(payload) > 60_000:
        raise ValueError('The allocation is too large to pass to Azure Pipelines. Split it into smaller runs.')
    return {'manifest': manifest, 'sha256': hashlib.sha256(payload).hexdigest(), 'target': target}


def queue_approved_build(runs, projects, plan):
    manifest, digest, target = (plan[key] for key in ('manifest', 'sha256', 'target'))
    run_id = manifest['run_id']
    payload = manifest_bytes(manifest)
    # Read-only verification occurs before claiming the one allowed queue attempt.
    projects.check_build_target(target)

    def claim(run):
        if run.get('approved_build'):
            raise ValueError('A build was already requested for this allocation. Check its recorded status before starting a new run.')
        if hashlib.sha256(manifest_bytes(allocation_manifest(run))).hexdigest() != digest:
            raise ValueError('The allocation changed. Ask to review the build again.')
        run['approved_build'] = {'status': 'queue_requested', 'sha256': digest, 'target': target, 'manifest': manifest}

    runs.update(run_id, claim)
    try:
        build = projects.queue_allocation(target, base64.b64encode(payload).decode('ascii'), digest)
    except (KeyError, TypeError, ValueError, OSError) as exc:
        runs.update(run_id, lambda run: run['approved_build'].update(status='queue_unknown'))
        raise ValueError('Azure did not confirm the build request. Check the target pipeline before starting another run.') from exc
    runs.update(run_id, lambda run: run['approved_build'].update(status='queued', **build))
    return build
