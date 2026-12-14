"""Add five human-gated demonstration repos to each existing InfraOps demo project."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from getpass import getpass
import json
from uuid import UUID

from examples.seed_devops_demos import DEMOS
from infraops.devops_projects import BRANCH, DevOpsProjects


REPOSITORIES = ('ML', 'Models', 'Samples', 'Notebooks', 'Deployments')
PIPELINE_FILE = 'azure-demo-ci.yml'
PIPELINE_YAML = '''trigger: none
pr: none
stages:
  - stage: Approval
    displayName: Human approval
    jobs:
      - job: ReviewCI
        displayName: Review repository build
        pool: server
        timeoutInMinutes: 1441
        steps:
          - task: ManualValidation@1
            timeoutInMinutes: 1440
            displayName: Approve repository tests
            inputs:
              notifyUsers: ''
              allowApproversToApproveTheirOwnRuns: true
              onTimeout: reject
              instructions: Review the source branch and commit. Resume to run the demo tests or reject to stop.
  - stage: Test
    displayName: Run demo tests
    dependsOn: Approval
    condition: and(succeeded(), eq(dependencies.Approval.result, 'Succeeded'))
    jobs:
      - job: UnitTests
        pool:
          vmImage: ubuntu-latest
        timeoutInMinutes: 5
        steps:
          - checkout: self
            persistCredentials: false
          - bash: python3 -m unittest -v test_demo.py
            displayName: Test repository example
'''


def files_for(name, passes):
    files = {PIPELINE_FILE: PIPELINE_YAML, 'README.md': f'# {name} demo\n\n'
             f'The Python test is expected to {"pass" if passes else "fail intentionally"}. '
             'This pipeline only runs the example tests and does not deploy resources.\n'}
    if name == 'ML':
        files['example.py'] = 'def predict(x):\n    return 2 * x + 1\n'
        imports = 'from example import predict'
        statement = f'self.assertEqual(predict(3), {7 if passes else 8})'
    elif name == 'Models':
        files['model.json'] = json.dumps({'name': 'toy-linear-model', 'schema': 1 if passes else 2}) + '\n'
        imports = 'import json\nfrom pathlib import Path'
        statement = 'self.assertEqual(json.loads(Path("model.json").read_text())["schema"], 1)'
    elif name == 'Samples':
        files['example.py'] = f'def health():\n    return {"ok" if passes else "error"!r}\n'
        imports = 'from example import health'
        statement = 'self.assertEqual(health(), "ok")'
    elif name == 'Notebooks':
        files['demo.ipynb'] = json.dumps({'nbformat': 4, 'nbformat_minor': 5, 'metadata': {}, 'cells': [
            {'id': 'demo', 'cell_type': 'code', 'metadata': {}, 'execution_count': None, 'outputs': [],
             'source': ['print(2 + 2)']} if passes else {'id': 'demo', 'cell_type': 'markdown', 'metadata': {}, 'source': []}]}, indent=2) + '\n'
        imports = 'import json\nfrom pathlib import Path'
        statement = 'self.assertEqual(json.loads(Path("demo.ipynb").read_text())["cells"][0]["cell_type"], "code")'
    else:
        files['deployment.json'] = json.dumps({'environment': 'demo', 'replicas': 1 if passes else 0}) + '\n'
        imports = 'import json\nfrom pathlib import Path'
        statement = 'self.assertGreater(json.loads(Path("deployment.json").read_text())["replicas"], 0)'
    files['test_demo.py'] = f'import unittest\n{imports}\n\n\nclass ExampleTests(unittest.TestCase):\n    def test_example(self):\n        {statement}\n'
    return files


def seed_repo(client, name, passes, existing_repos, existing_pipelines):
    files = files_for(name, passes)
    existing = existing_repos.get(name.casefold())
    if existing:
        repository = existing
    else:
        repository = client.request('git/repositories', 'POST', json={'name': name})
    repo_id = str(UUID(repository['id']))
    repo_path = f'git/repositories/{repo_id}'
    refs = client.request(f'{repo_path}/refs').get('value', [])
    if refs:
        # Reuse only previously seeded demo content. Never replace an existing repository.
        for filename, expected in files.items():
            item = client.request(f'{repo_path}/items', params={'path': f'/{filename}', 'includeContent': 'true', '$format': 'json',
                                  'versionDescriptor.version': 'main', 'versionDescriptor.versionType': 'branch'})
            if (item.get('content') or '').replace('\r\n', '\n') != expected:
                raise ValueError(f'Existing {name} repository has different content and was left unchanged.')
    else:
        client.request(f'{repo_path}/pushes', 'POST', json={
            'refUpdates': [{'name': BRANCH, 'oldObjectId': '0' * 40}],
            'commits': [{'comment': f'Add {name} HITL demo', 'changes': [
                {'changeType': 'add', 'item': {'path': f'/{filename}'}, 'newContent': {'contentType': 'rawtext', 'content': content}}
                for filename, content in files.items()]}]})
    if repository.get('defaultBranch') != BRANCH:
        client.request(repo_path, 'PATCH', json={'defaultBranch': BRANCH})
    name_ci = f'{name} Demo CI'
    pipeline = existing_pipelines.get(name_ci.casefold())
    if pipeline:
        definition = client.request(f"build/definitions/{int(pipeline['id'])}")
        if (definition.get('repository', {}).get('id', '').casefold() != repo_id or
                (definition.get('process', {}).get('yamlFilename') or '').lstrip('/') != PIPELINE_FILE):
            raise ValueError(f'Existing pipeline {name_ci} points to different source and was left unchanged.')
    else:
        pipeline = client.request('pipelines', 'POST', json={'name': name_ci, 'configuration': {
            'type': 'yaml', 'path': f'/{PIPELINE_FILE}',
            'repository': {'id': repo_id, 'name': repository['name'], 'type': 'azureReposGit'}}})
    return {'repo': name, 'repo_id': repo_id, 'pipeline_id': int(pipeline['id']), 'expected': 'passed' if passes else 'failed'}


def expand(projects, project, passing_project):
    client = projects.builds(project['id'])
    if project['visibility'] != 'private' or project['state'] != 'wellFormed':
        return [{'project': project['name'], 'error': 'Expected a ready private demo project.'}]
    repos = {row['name'].casefold(): row for row in projects.repository_records(project['id'])}
    pipelines = {row['name'].casefold(): row for row in client.request('pipelines').get('value', [])}
    rows = []
    for name in REPOSITORIES:
        try:
            result = seed_repo(client, name, passing_project or name not in {'Models', 'Deployments'}, repos, pipelines)
        except (KeyError, TypeError, ValueError) as exc:
            result = {'repo': name, 'error': str(exc) if isinstance(exc, ValueError) else 'Unexpected Azure DevOps response'}
        result.update(project=project['name'], project_id=project['id'])
        print(json.dumps(result), flush=True)
        rows.append(result)
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('organization')
    args = parser.parse_args()
    projects = DevOpsProjects(args.organization, getpass('Azure DevOps PAT: ').strip())
    try:
        by_name = {row['name'].casefold(): row for row in projects.list_projects()}
        selected = [(by_name[name.casefold()], passes) for name, _, passes in DEMOS if name.casefold() in by_name]
        if len(selected) != len(DEMOS):
            raise ValueError(f'Expected access to all five demo projects; Azure returned {len(selected)}.')
        with ThreadPoolExecutor(max_workers=5) as pool:
            batches = list(pool.map(lambda item: expand(projects, *item), selected))
    except (ValueError, KeyError, TypeError) as exc:
        print(f'Demo expansion stopped: {exc}', flush=True)
        return 2
    failures = sum('error' in row for batch in batches for row in batch)
    print(f'{len(REPOSITORIES) * len(selected) - failures} repo/pipeline pairs verified; {failures} incomplete.', flush=True)
    return int(bool(failures))


if __name__ == '__main__':
    raise SystemExit(main())
