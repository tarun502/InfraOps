"""Read Azure Repos builds and prepare pinned YAML deployment runs for approval."""

from hashlib import sha256
import re
from uuid import UUID

import yaml

from .devops_projects import PIPELINE, PIPELINE_YAML


def branch_ref(value):
    branch = value if value.startswith('refs/') else f'refs/heads/{value}'
    if (not re.fullmatch(r'refs/heads/[A-Za-z0-9][A-Za-z0-9._/-]{0,199}', branch)
            or '..' in branch or '//' in branch or branch.endswith(('/', '.'))):
        raise ValueError('Choose a Git branch such as main or release/staging.')
    return branch


def pipeline_jobs(document):
    if not isinstance(document, dict):
        raise ValueError('Azure DevOps did not return a YAML pipeline to review.')
    jobs = list(document.get('jobs', []))
    for stage in document.get('stages', []):
        jobs.extend(stage.get('jobs', []))
    return [job for job in jobs if isinstance(job, dict)]


def deployment_environments(jobs):
    names = set()
    for job in jobs:
        if 'deployment' not in job:
            continue
        environment = job.get('environment')
        if isinstance(environment, dict):
            resource = environment.get('resourceName')
            environment = environment.get('name')
            if resource and isinstance(environment, str):
                environment = f'{environment}.{resource}'
        if not isinstance(environment, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9 ._-]{0,199}', environment):
            raise ValueError('The deployment pipeline must declare a concrete Azure DevOps environment for review.')
        names.add(environment)
    if not names:
        raise ValueError('That YAML pipeline has no deployment job with an Azure DevOps environment.')
    return sorted(names)


class Repositories:
    def __init__(self, projects):
        self.projects = projects

    def list(self, project_id=None):
        rows = self.projects.repository_records(project_id)
        repositories = []
        for row in rows:
            project = row.get('project', {})
            owner = str(UUID(project.get('id') or project_id))
            if row.get('isDisabled') or (project_id and owner != project_id):
                continue
            repo_id = str(UUID(row['id']))
            repositories.append({'id': repo_id, 'name': row['name'], 'project_id': owner,
                                 'project': project.get('name'), 'branch': row.get('defaultBranch'),
                                 'url': f'{self.projects.base}/{owner}/_git/{repo_id}'})
        return repositories

    def pipelines(self, repository):
        devops = self.projects.builds(repository['project_id'])
        data = devops.request('build/definitions', params={
            'repositoryId': repository['id'], 'repositoryType': 'TfsGit', '$top': 100,
            'includeAllProperties': 'true', 'includeLatestBuilds': 'true'})
        return [{'id': int(row['id']), 'name': row['name'], 'path': row.get('path'),
                 'yaml': row.get('process', {}).get('yamlFilename'),
                 'queue_status': row.get('queueStatus'),
                 'latest_build': (row.get('latestBuild') or {}).get('id'),
                 'latest_status': (row.get('latestBuild') or {}).get('result') or (row.get('latestBuild') or {}).get('status')}
                for row in data.get('value', [])
                if row.get('repository', {}).get('id', '').casefold() == repository['id'].casefold()]

    def overview(self, repository, branch=None):
        devops = self.projects.builds(repository['project_id'])
        return {'repository': repository, 'pipelines': self.pipelines(repository),
                'builds': devops.list_builds(repository_id=repository['id'], branch=branch_ref(branch) if branch else None)}

    def deployment_target(self, repository, pipeline_id, requested_branch):
        return self._review_target(repository, pipeline_id, requested_branch, kind='deployment')

    def ci_target(self, repository, pipeline_id, requested_branch):
        return self._review_target(repository, pipeline_id, requested_branch, kind='ci')

    def _review_target(self, repository, pipeline_id, requested_branch, *, kind):
        devops = self.projects.builds(repository['project_id'])
        definition = devops.request(f'build/definitions/{int(pipeline_id)}')
        configured = definition.get('repository', {})
        yaml_path = (definition.get('process', {}).get('yamlFilename') or '').lstrip('/')
        if configured.get('id', '').casefold() != repository['id'].casefold() or configured.get('type', '').casefold() != 'tfsgit':
            raise ValueError('That pipeline is not configured for the selected Azure repository.')
        if not yaml_path or yaml_path == PIPELINE_YAML or definition['name'] == PIPELINE:
            raise ValueError('Choose an existing repository YAML pipeline. Use the allocation review flow for the InfraOps allocation pipeline.')
        if definition.get('queueStatus') not in {None, 'enabled'}:
            raise ValueError('Azure DevOps has disabled queueing for that pipeline.')
        if not (requested_branch or repository['branch']):
            raise ValueError('The repository has no default branch. Specify an existing branch.')
        branch = branch_ref(requested_branch or repository['branch'])
        refs = devops.request(f"git/repositories/{repository['id']}/refs", params={'filter': branch.removeprefix('refs/')})
        revision = next((row['objectId'] for row in refs.get('value', []) if row['name'] == branch), '')
        if not re.fullmatch(r'[a-fA-F0-9]{40}', revision):
            raise ValueError(f'The repository branch {branch} could not be resolved to a commit.')
        target = {'organization': self.projects.organization, 'repository': repository, 'pipeline_id': int(pipeline_id),
                  'pipeline': definition['name'], 'version': int(definition['revision']), 'yaml': yaml_path,
                  'branch': branch, 'commit': revision, 'kind': kind}
        preview = self._pipeline_run(target, preview=True).get('finalYaml')
        if not isinstance(preview, str) or not preview or len(preview) > 1_000_000:
            raise ValueError('Azure DevOps did not return an expanded YAML pipeline to review.')
        try:
            jobs = pipeline_jobs(yaml.safe_load(preview))
        except (yaml.YAMLError, TypeError, AttributeError) as exc:
            raise ValueError('Azure DevOps returned an invalid pipeline preview.') from exc
        if kind == 'deployment':
            target['environments'] = deployment_environments(jobs)
        else:
            if any('deployment' in job for job in jobs):
                raise ValueError('This pipeline contains a deployment job. Ask to prepare a deployment so you can review its environments.')
            target['manual_validation'] = any(job.get('pool') in ('server', {'name': 'server'}) and any(
                isinstance(step, dict) and step.get('task', '').startswith('ManualValidation@') for step in job.get('steps', []))
                for job in jobs)
        target['preview_sha256'] = sha256(preview.encode('utf-8')).hexdigest()
        return target

    def _pipeline_run(self, target, *, preview):
        devops = self.projects.builds(target['repository']['project_id'])
        endpoint = 'preview' if preview else 'runs'
        return devops.request(f"pipelines/{target['pipeline_id']}/{endpoint}", 'POST',
                              params={'pipelineVersion': target['version']}, json={
            'previewRun': preview,
            'resources': {'repositories': {'self': {'refName': target['branch'], 'version': target['commit']}}}})

    def queue_deployment(self, target):
        return self.queue_reviewed_pipeline(target)

    def queue_reviewed_pipeline(self, target):
        repository = target['repository']
        current = self._review_target(repository, target['pipeline_id'], target['branch'], kind=target['kind'])
        if current != target:
            raise ValueError('The pipeline changed since review. Request a new proposal.')
        try:
            run = self._pipeline_run(target, preview=False)
            build_id = int(run['id'])
        except (ValueError, KeyError, TypeError) as exc:
            raise ValueError('Azure DevOps did not confirm queueing. Check the pipeline runs before retrying.') from exc
        return {'id': build_id, 'url': f"{self.projects.builds(repository['project_id']).base}/_build/results?buildId={build_id}"}

    def branches(self, repository):
        client = self.projects.builds(repository['project_id'])
        data = client.request(f"git/repositories/{repository['id']}/refs", params={'filter': 'heads/', '$top': 100})
        return [row['name'].removeprefix('refs/heads/') for row in data.get('value', [])]
