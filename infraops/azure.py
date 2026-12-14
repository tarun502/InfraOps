"""Explicit, opt-in Azure Resource Manager and Azure DevOps integrations."""

import os
import re
import shutil
import subprocess
from urllib.parse import quote, urlsplit
from uuid import UUID

import httpx

from .planning import Sku


def azure_cli_token(subscription: str) -> str:
    az = shutil.which('az')
    if not az:
        raise ValueError('Azure CLI is required for the live catalog. Install it and sign in with az login.')
    try:
        process = subprocess.run([az, 'account', 'get-access-token', '--subscription', subscription,
                                  '--resource', 'https://management.azure.com/', '--query', 'accessToken', '-o', 'tsv'],
                                 capture_output=True, text=True, timeout=30, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError('Azure CLI could not acquire a Resource Manager token') from exc
    if process.returncode or not process.stdout.strip():
        raise ValueError('Azure sign-in failed for the configured subscription. Check az login and access.')
    return process.stdout.strip()


def _request(client, service, method, url, **kwargs):
    try:
        response = client.request(method, url, **kwargs)
        response.raise_for_status()
        payload = response.json()
    except httpx.HTTPStatusError as exc:
        raise ValueError(f'{service} returned HTTP {exc.response.status_code}') from exc
    except (httpx.RequestError, ValueError) as exc:
        raise ValueError(f'{service} request failed or returned an unreadable response') from exc
    if not isinstance(payload, dict):
        raise ValueError(f'{service} returned an unexpected response')
    return payload


class AzureCatalog:
    def __init__(self, subscription, *, token_provider=azure_cli_token, transport=None):
        try:
            self.subscription = str(UUID(subscription))
        except (ValueError, AttributeError) as exc:
            raise ValueError('Set INFRA_AZURE_SUBSCRIPTION to a valid Azure subscription ID') from exc
        self.token_provider = token_provider
        self.transport = transport

    def __call__(self, region):
        path = f'/subscriptions/{self.subscription}/providers/Microsoft.Compute/skus'
        url = f'https://management.azure.com{path}'
        params = {'api-version': '2021-07-01', '$filter': f"location eq '{region}'"}
        headers = {'Authorization': f'Bearer {self.token_provider(self.subscription)}'}
        catalog = {}
        with httpx.Client(transport=self.transport, timeout=20) as client:
            for _ in range(100):
                page = _request(client, 'Azure Resource Manager', 'GET', url, params=params, headers=headers)
                for item in page.get('value', []):
                    sku = _regional_vm(item, region)
                    if sku is not None:
                        catalog[sku.name] = sku
                url = page.get('nextLink')
                if not url:
                    return list(catalog.values())
                target = urlsplit(url)
                if (target.scheme, target.netloc, target.path.casefold()) != ('https', 'management.azure.com', path.casefold()):
                    raise ValueError('Azure returned an unexpected catalog pagination URL')
                params = None
        raise ValueError('Azure SKU catalog exceeded the pagination limit')


def _regional_vm(item, region):
    if item.get('resourceType', '').lower() != 'virtualmachines' or region not in item.get('locations', []):
        return None
    for restriction in item.get('restrictions', []):
        if restriction.get('type', '').lower() == 'location':
            locations = restriction.get('restrictionInfo', {}).get('locations') or restriction.get('values', [])
            if not locations or region in locations:
                return None
    capabilities = {entry['name']: entry['value'] for entry in item.get('capabilities', [])}
    try:
        cpu = int(capabilities.get('vCPUsAvailable', capabilities['vCPUs']))
        memory = float(capabilities['MemoryGB'])
        if cpu > 0 and memory > 0:
            return Sku(name=item['name'], vcpus=cpu, memory_gib=memory)
    except (KeyError, ValueError, TypeError):
        return None
    return None


class DevOps:
    def __init__(self, organization, project, pat, definition=None, *, transport=None):
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9-]{0,49}', organization or '') or not project or not pat:
            raise ValueError('Configure INFRA_DEVOPS_ORG, INFRA_DEVOPS_PROJECT and INFRA_DEVOPS_PAT')
        self.base = f'https://dev.azure.com/{organization}/{quote(project, safe="")}'
        self.auth = httpx.BasicAuth('', pat)
        self._pat = pat
        try:
            self.definition = int(definition) if definition else None
        except ValueError as exc:
            raise ValueError('INFRA_DEVOPS_DEFINITION must be a positive pipeline ID') from exc
        if self.definition is not None and self.definition < 1:
            raise ValueError('INFRA_DEVOPS_DEFINITION must be a positive pipeline ID')
        self.transport = transport

    @classmethod
    def from_env(cls):
        return cls(os.getenv('INFRA_DEVOPS_ORG'), os.getenv('INFRA_DEVOPS_PROJECT'),
                   os.getenv('INFRA_DEVOPS_PAT'), os.getenv('INFRA_DEVOPS_DEFINITION'))

    def request(self, path, method='GET', params=None, **kwargs):
        with httpx.Client(auth=self.auth, transport=self.transport, timeout=20) as client:
            return _request(client, 'Azure DevOps', method, f'{self.base}/_apis/{path}',
                            params={'api-version': '7.1', **(params or {})}, **kwargs)

    def _builds(self, method='GET', suffix='', params=None, **kwargs):
        return self.request(f'build/builds{suffix}', method, params, **kwargs)

    def _summary(self, build):
        build_id = int(build['id'])
        return {'id': build_id, 'name': build.get('definition', {}).get('name', 'Pipeline'),
                'definition': build.get('definition', {}).get('id'),
                'repository_id': (build.get('repository') or {}).get('id'),
                'number': build.get('buildNumber'), 'status': build.get('status'), 'result': build.get('result'),
                'branch': build.get('sourceBranch'), 'created': build.get('queueTime'),
                'started': build.get('startTime'), 'finished': build.get('finishTime'),
                'url': f'{self.base}/_build/results?buildId={build_id}'}

    def list_builds(self, *, repository_id=None, branch=None, limit=25):
        params = {'$top': limit, 'queryOrder': 'queueTimeDescending'}
        if self.definition:
            params['definitions'] = self.definition
        if repository_id:
            params.update(repositoryId=repository_id, repositoryType='TfsGit')
        if branch:
            params['branchName'] = branch
        return [self._summary(build) for build in self._builds(params=params).get('value', [])]

    def get_build(self, build_id, *, repository_id=None):
        suffix = f'/{int(build_id)}'
        record = self._builds(suffix=suffix)
        if repository_id and record.get('repository', {}).get('id', '').casefold() != repository_id.casefold():
            raise ValueError('That build belongs to a different repository')
        build = self._summary(record)
        build['stages'] = []
        try:
            timeline = self._builds(suffix=f'{suffix}/timeline')
        except ValueError:
            build['timeline_error'] = 'The Azure DevOps timeline is currently unavailable.'
            return build
        records = sorted(timeline.get('records', []), key=lambda record: record.get('order') or 0)
        approvals = {}
        for record in records:
            if record.get('state') != 'inProgress':
                continue
            for field in ('identifier', 'id'):
                identifier = record.get(field)
                try:
                    key = str(UUID(identifier))
                except (ValueError, TypeError, AttributeError):
                    continue
                approvals.setdefault(key, record.get('name') or 'Human approval')
        build['approval_candidates'] = approvals
        build['stages'] = [{**{key: record.get(key) for key in ('id', 'parentId', 'type', 'name', 'state', 'result',
                                                           'startTime', 'finishTime', 'warningCount', 'errorCount')},
                            'log_id': (record.get('log') or {}).get('id')}
                           for record in records if record.get('type', '').lower() in {'stage', 'job', 'task'}]
        return build

    def pending_approvals(self, build):
        candidates = build.get('approval_candidates', {})
        if not candidates or build['status'] == 'completed':
            return []
        approvals = self.request('pipelines/approvals', params={'approvalIds': ','.join(candidates), 'state': 'pending', '$expand': 'permissions'})
        return [{'id': row['id'].lower(), 'name': candidates[row['id'].lower()], 'instructions': (row.get('instructions') or '')[:1000]}
                for row in approvals.get('value', []) if row.get('status') == 'pending' and row['id'].lower() in candidates]

    def decide_approval(self, build_id, approval_id, decision):
        key = str(UUID(str(approval_id)))
        build = self.get_build(build_id)
        if key not in {row['id'] for row in self.pending_approvals(build)}:
            raise ValueError('This approval is no longer pending for the selected Azure DevOps run.')
        response = self.request('pipelines/approvals', 'PATCH', json=[{
            'approvalId': key, 'status': decision, 'comment': 'Reviewed in InfraOps'}])
        approval = next((row for row in response.get('value', []) if row.get('id', '').lower() == key), None)
        if not approval:
            raise ValueError('Azure DevOps did not confirm your approval decision. Refresh the run before retrying.')
        return approval.get('status')

    def build_logs(self, build, *, log_id=None):
        path = f"build/builds/{int(build['id'])}/logs"
        entries = {int(row['id']): int(row.get('lineCount') or 0) for row in self.request(path).get('value', [])}
        labels = {row['log_id']: row for row in build.get('stages', []) if row.get('log_id') is not None}
        if log_id is not None and log_id not in entries:
            raise ValueError('That log is not available for this build.')
        ordered = sorted(entries, key=lambda key: (bool(labels.get(key, {}).get('errorCount')),
                         labels.get(key, {}).get('result') == 'failed', key), reverse=True)
        selected = [log_id] if log_id is not None else ordered[:4]
        logs = []
        with httpx.Client(auth=self.auth, transport=self.transport, timeout=20) as client:
            for key in selected:
                params = {'api-version': '7.1', 'startLine': max(entries[key] - 120, 0)}
                try:
                    with client.stream('GET', f'{self.base}/_apis/{path}/{key}', params=params,
                                       headers={'Accept': 'text/plain'}) as response:
                        response.raise_for_status()
                        if 'text/plain' not in response.headers.get('content-type', '').casefold():
                            raise ValueError('Azure DevOps did not return a plain-text build log.')
                        lines = bytearray()
                        for chunk in response.iter_bytes(chunk_size=4096):
                            lines.extend(chunk)
                            if len(lines) >= 12000:
                                break
                except httpx.HTTPError as exc:
                    raise ValueError(f'Azure DevOps could not read build log #{key}.') from exc
                content = lines[:12000].decode('utf-8', errors='replace')
                content = content.replace(self._pat, '[redacted]')
                content = re.sub(r'\b(?=[A-Za-z0-9]{84}\b)[A-Za-z0-9]+AZDO[A-Za-z0-9]{3,8}\b', '[redacted PAT]', content)
                content = re.sub(r'(?i)\b(Bearer|Basic) [A-Za-z0-9+/_=.\-]{12,}', r'\1 [redacted]', content)
                logs.append({'id': key, 'name': labels.get(key, {}).get('name') or f'Log #{key}', 'text': content or '(empty log)'})
        return logs

    def check_queue_request(self, branch, approved):
        if not approved:
            raise ValueError('Queueing an Azure DevOps pipeline requires explicit approval')
        if not self.definition:
            raise ValueError('Set INFRA_DEVOPS_DEFINITION before queueing')
        if not re.fullmatch(r'refs/heads/[A-Za-z0-9][A-Za-z0-9._/-]{0,199}', branch) or '..' in branch or branch.endswith('/'):
            raise ValueError('Provide a full branch ref such as refs/heads/main')

    def queue(self, branch, *, module='examples/compute', approved=False):
        self.check_queue_request(branch, approved)
        build = self._builds('POST', json={'definition': {'id': self.definition}, 'sourceBranch': branch,
                                           'templateParameters': {'modulePath': module}})
        return self._summary(build)
