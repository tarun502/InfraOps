"""Create and inspect Azure DevOps Services projects using a short-lived client."""

import re
from pathlib import Path
from time import monotonic, sleep
from urllib.parse import quote
from uuid import UUID

import httpx

from .azure import DevOps, _request


BRANCH = 'refs/heads/main'
PIPELINE = 'InfraOps Approved Allocation'
PIPELINE_YAML = 'azure-allocation-pipeline.yml'
PIPELINE_FILES = (PIPELINE_YAML, 'pipeline/compile_allocation.py')
STARTER_FILES = (*PIPELINE_FILES, 'examples/compute/main.tf', 'examples/compute/modules/allocation/main.tf')
SOURCE_ROOT = Path(__file__).resolve().parent.parent


def starter_changes():
    return [{'changeType': 'add', 'item': {'path': f'/{filename}'},
             'newContent': {'content': (SOURCE_ROOT / filename).read_text(encoding='utf-8'), 'contentType': 'rawtext'}}
            for filename in STARTER_FILES]


class DevOpsProjects:
    def __init__(self, organization, pat, *, transport=None):
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9-]{0,49}', organization) or not pat:
            raise ValueError('Enter an Azure DevOps organization slug and PAT')
        self.organization = organization
        self.base = f'https://dev.azure.com/{organization}'
        self.pat = pat
        self.transport = transport

    def _call(self, path, method='GET', **kwargs):
        options = {'api-version': '7.1', **kwargs.pop('params', {})}
        with httpx.Client(auth=httpx.BasicAuth('', self.pat), transport=self.transport, timeout=20) as client:
            return _request(client, 'Azure DevOps', method, f'{self.base}/_apis/{path}', params=options, **kwargs)

    def _project_summary(self, project):
        project_id = str(UUID(project['id']))
        return {'id': project_id, 'name': project['name'], 'state': project.get('state'),
                'visibility': project.get('visibility'), 'url': f'{self.base}/{quote(project_id)}'}

    def list_projects(self):
        data = self._call('projects', params={'$top': 100, 'stateFilter': 'all'})
        return [self._project_summary(project) for project in data.get('value', [])]

    def project(self, project_id):
        return self._project_summary(self._call(f'projects/{UUID(project_id)}'))

    def builds(self, project_id):
        return DevOps(self.organization, str(UUID(project_id)), self.pat, transport=self.transport)

    def repository_records(self, project_id=None):
        if project_id:
            data = self.builds(project_id).request('git/repositories')
        else:
            data = self._call('git/repositories')
        return data.get('value', [])

    @staticmethod
    def validate_name(name):
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9 _-]{0,62}', name) or name.endswith(' '):
            raise ValueError('Use 1 to 63 letters, digits, spaces, hyphens or underscores for the project name')
        return name

    def create_project(self, name, *, approved=False, wait_seconds=90):
        if not approved:
            raise ValueError('Confirm creation of the Azure DevOps project')
        self.validate_name(name)
        changes = starter_changes()
        result = {'name': name, 'status': 'incomplete', 'step': 'Create project'}
        try:
            operation = self._call('projects', 'POST', json={
                'name': name, 'description': 'Terraform validation project created by InfraOps', 'visibility': 'private',
                'capabilities': {'versioncontrol': {'sourceControlType': 'Git'},
                                 'processTemplate': {'templateTypeId': '6b724908-ef14-45cf-84f8-768b5384da45'}}})
            operation_id = str(UUID(operation['id']))
            result.update(operation_id=operation_id, step='Wait for project')
            deadline = monotonic() + wait_seconds
            while True:
                status = self._call(f'operations/{operation_id}')['status']
                result['operation_status'] = status
                if status == 'succeeded':
                    break
                if status in {'failed', 'cancelled', 'canceled'}:
                    raise ValueError(f'Azure project creation {status}')
                if monotonic() >= deadline:
                    raise ValueError('Azure is still creating the project. Refresh the project list to check its status.')
                sleep(min(2, max(0, deadline - monotonic())))

            project = self._project_summary(self._call(f'projects/{quote(name, safe="")}'))
            result.update(project=project, step='Find default repository')
            devops = self.builds(project['id'])
            repository = devops.request('git/repositories/' + quote(name, safe=''))
            repository_id = str(UUID(repository['id']))
            result.update(repository_id=repository_id, step='Seed Terraform repository')
            devops.request(f'git/repositories/{repository_id}/pushes', 'POST', json={
                'refUpdates': [{'name': BRANCH, 'oldObjectId': '0' * 40}],
                'commits': [{'comment': 'Add InfraOps Terraform validation starter', 'changes': changes}]})
            result['step'] = 'Set default branch'
            devops.request(f'git/repositories/{repository_id}', 'PATCH', json={'defaultBranch': BRANCH})
            result['step'] = 'Create validation pipeline'
            pipeline = devops.request('pipelines', 'POST', json={'name': PIPELINE, 'configuration': {
                'type': 'yaml', 'path': f'/{PIPELINE_YAML}',
                'repository': {'id': repository_id, 'name': repository['name'], 'type': 'azureReposGit'}}})
            result.update(pipeline_id=int(pipeline['id']), status='ready', step='Await allocation review')
        except (KeyError, TypeError, ValueError) as exc:
            result['error'] = (str(exc) if type(exc) is ValueError and str(exc).startswith('Azure')
                               else 'Azure DevOps returned an unexpected response')
        return result

    def build_target(self, project):
        if project.get('state') != 'wellFormed' or project.get('visibility') != 'private':
            raise ValueError('Choose a ready, private Azure DevOps project for the allocation build.')
        devops = self.builds(project['id'])
        rows = devops.request('pipelines').get('value', [])
        matches = [int(row['id']) for row in rows if row['name'] == PIPELINE]
        if len(matches) != 1:
            raise ValueError(f'The project must contain one pipeline named {PIPELINE}.')
        definition = devops.request(f'build/definitions/{matches[0]}')
        repository = definition['repository']
        if (repository['type'].casefold() != 'tfsgit' or definition['process']['yamlFilename'].lstrip('/') != PIPELINE_YAML):
            raise ValueError('The pipeline must use the InfraOps allocation YAML in Azure Repos.')
        repository_id = str(UUID(repository['id']))
        refs = devops.request(f'git/repositories/{repository_id}/refs', params={'filter': 'heads/main'})['value']
        commit = next((ref['objectId'] for ref in refs if ref['name'] == BRANCH), '')
        if not re.fullmatch(r'[a-fA-F0-9]{40}', commit):
            raise ValueError('The allocation pipeline requires a commit on the main branch.')
        target = {'organization': self.organization, 'project_id': project['id'], 'project': project['name'],
                  'pipeline': PIPELINE, 'pipeline_id': matches[0], 'revision': int(definition['revision']),
                  'repository_id': repository_id, 'branch': BRANCH, 'commit': commit}
        self._verify_files(devops, target)
        return target

    def _verify_files(self, devops, target):
        for filename in PIPELINE_FILES:
            item = devops.request(f"git/repositories/{target['repository_id']}/items", params={
                'path': f'/{filename}', '$format': 'json', 'includeContent': 'true',
                'versionDescriptor.version': target['commit'], 'versionDescriptor.versionType': 'commit'})
            if (item.get('content') or '').replace('\r\n', '\n') != (SOURCE_ROOT / filename).read_text(encoding='utf-8'):
                raise ValueError(f'The remote {filename} differs from the bundled validation pipeline. Update it before requesting approval.')

    def check_build_target(self, target):
        project = self.project(target['project_id'])
        if self.build_target(project) != target:
            raise ValueError('The pipeline target changed since review. Request a new build proposal.')

    def queue_allocation(self, target, encoded_manifest, digest):
        devops = self.builds(target['project_id'])
        result = devops.request(f"pipelines/{target['pipeline_id']}/runs", 'POST',
                                params={'pipelineVersion': target['revision']}, json={
            'resources': {'repositories': {'self': {'refName': target['branch'], 'version': target['commit']}}},
            'templateParameters': {'allocationBase64': encoded_manifest, 'allocationSha256': digest}})
        build_id = int(result['id'])
        return {'build_id': build_id, 'build_url': f'{devops.base}/_build/results?buildId={build_id}'}
