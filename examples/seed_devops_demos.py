"""Seed five private Azure DevOps CI examples with deliberate pass/fail outcomes."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from getpass import getpass
import json
import sys
from time import monotonic, sleep

import httpx

from infraops.devops_projects import BRANCH, DevOpsProjects


DEMOS = (
    ('InfraOps Demo API Pass', 'api', True),
    ('InfraOps Demo Worker Pass', 'worker', True),
    ('InfraOps Demo Web Pass', 'web', True),
    ('InfraOps Demo API Fail', 'api', False),
    ('InfraOps Demo Worker Fail', 'worker', False),
)
DEMO_PIPELINE = 'InfraOps Demo CI'
DEMO_YAML = 'azure-demo-ci.yml'


def fixture_changes(component, passes):
    files = {
        DEMO_YAML: '''trigger: none
pr: none
pool:
  vmImage: ubuntu-latest
stages:
  - stage: Test
    displayName: Run demo tests
    jobs:
      - job: UnitTests
        timeoutInMinutes: 5
        steps:
          - checkout: self
            persistCredentials: false
          - bash: python3 -m unittest -v test_demo.py
            displayName: Test demo service
''',
        'demo_service.py': f'def health_check():\n    return {{"component": {component!r}, "ready": {passes!r}}}\n',
        'test_demo.py': '''import unittest

from demo_service import health_check


class ServiceHealthTests(unittest.TestCase):
    def test_service_reports_ready(self):
        self.assertTrue(health_check()["ready"], "Demo service readiness check failed")
''',
        'README.md': (f'# InfraOps {component} demo\n\n'
                      f'The CI test is expected to {"pass" if passes else "fail intentionally"}. '
                      'It checks a local Python function and does not deploy anything.\n'),
    }
    return [{'changeType': 'add', 'item': {'path': f'/{name}'},
             'newContent': {'contentType': 'rawtext', 'content': content}} for name, content in files.items()]


def seed(projects, name, component, passes):
    setup = projects.create_project(name, approved=True)
    if setup['status'] != 'ready':
        return {'project_name': name, 'expected': 'succeeded' if passes else 'failed', **setup}
    project = setup['project']
    devops = projects.builds(project['id'])
    repository = setup['repository_id']
    result = {'project_name': name, 'project_id': project['id'], 'project_url': project['url'],
              'repository_url': f'{devops.base}/_git/{repository}', 'expected': 'succeeded' if passes else 'failed'}
    try:
        refs = devops.request(f'git/repositories/{repository}/refs', params={'filter': 'heads/main'})['value']
        old = next(ref['objectId'] for ref in refs if ref['name'] == BRANCH)
        repo = devops.request(f'git/repositories/{repository}')
        devops.request(f'git/repositories/{repository}/pushes', 'POST', json={
            'refUpdates': [{'name': BRANCH, 'oldObjectId': old}],
            'commits': [{'comment': 'Add deterministic InfraOps CI demo', 'changes': fixture_changes(component, passes)}]})
        pipeline = devops.request('pipelines', 'POST', json={'name': DEMO_PIPELINE, 'configuration': {
            'type': 'yaml', 'path': f'/{DEMO_YAML}', 'repository': {'id': repository, 'name': repo['name'], 'type': 'azureReposGit'}}})
        result['pipeline_id'] = int(pipeline['id'])
        run = devops.request(f"pipelines/{result['pipeline_id']}/runs", 'POST', json={
            'resources': {'repositories': {'self': {'refName': BRANCH}}}})
        result.update(build_id=int(run['id']), build_url=f"{devops.base}/_build/results?buildId={int(run['id'])}", status='queued')
    except (KeyError, StopIteration, TypeError, ValueError) as exc:
        result.update(status='incomplete', error=str(exc) if isinstance(exc, ValueError) else 'Unexpected Azure DevOps response')
    return result


def monitor(projects, results, seconds):
    active = [result for result in results if result.get('build_id')]
    deadline = monotonic() + seconds
    while active:
        for result in active[:]:
            devops = projects.builds(result['project_id'])
            try:
                build = devops.get_build(result['build_id'])
            except ValueError as exc:
                result['monitor_error'] = str(exc)
                continue
            result.pop('monitor_error', None)
            result.update(status=build['status'], result=build['result'])
            if build['status'] == 'completed':
                result['stages'] = [stage for stage in build['stages'] if stage['type'] != 'Task']
                active.remove(result)
                print(json.dumps(result), flush=True)
        if not active or monotonic() >= deadline:
            return
        sleep(min(10, max(0, deadline - monotonic())))


def verify_interface(projects):
    credentials = {'organization': projects.organization, 'pat': projects.pat}
    expected = {name: 'succeeded' if passes else 'failed' for name, _, passes in DEMOS}
    with httpx.Client(base_url='http://127.0.0.1:8000', timeout=45, trust_env=False) as client:
        def read(path):
            response = client.post(path, json=credentials)
            if response.is_error:
                raise ValueError(f'InfraOps returned HTTP {response.status_code} for {path}')
            return response.json()

        def inspect(project):
            repo_path = f'/api/devops/projects/{project["id"]}/repositories'
            repo = next(item for item in read(repo_path + '/query') if item['name'] == project['name'])
            view = read(f'{repo_path}/{repo["id"]}/query')
            if not any(pipeline['name'] == DEMO_PIPELINE for pipeline in view['pipelines']):
                raise ValueError(f'{project["name"]}: the demo pipeline is missing from the repository view')
            build = next(item for item in view['builds'] if item['name'] == DEMO_PIPELINE)
            return {'project': project['name'], 'status': build['status'], 'result': build['result'],
                    'expected': expected[project['name']], 'url': build['url']}

        visible = [project for project in read('/api/devops/projects/query') if project['name'] in expected]
        with ThreadPoolExecutor(max_workers=5) as workers:
            results = list(workers.map(inspect, visible))
        for result in results:
            print(json.dumps(result), flush=True)
    if len(results) != len(expected):
        raise ValueError(f'InfraOps returned {len(results)} of the {len(expected)} demo projects')
    return int(any(result['status'] != 'completed' or result['result'] != result['expected'] for result in results))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('organization')
    parser.add_argument('--wait-seconds', type=int, default=240)
    parser.add_argument('--verify-interface', action='store_true', help='Only check existing demo runs through the local InfraOps API')
    args = parser.parse_args()
    if args.wait_seconds < 0:
        parser.error('Wait seconds must be zero or greater')
    projects = DevOpsProjects(args.organization, getpass('Azure DevOps PAT: ').strip())
    if args.verify_interface:
        try:
            return verify_interface(projects)
        except (ValueError, KeyError, StopIteration, httpx.HTTPError) as exc:
            print(f'Interface verification failed: {exc}', file=sys.stderr)
            return 2
    try:
        existing = {project['name'].casefold() for project in projects.list_projects()}
    except ValueError as exc:
        print(f'Access check failed: {exc}', file=sys.stderr)
        return 2
    selected = [demo for demo in DEMOS if demo[0].casefold() not in existing]
    for demo in DEMOS:
        if demo not in selected:
            print(f'Skipped existing project {demo[0]}', flush=True)
    with ThreadPoolExecutor(max_workers=2) as workers:
        results = []
        for result in workers.map(lambda demo: seed(projects, *demo), selected):
            print(json.dumps(result), flush=True)
            results.append(result)
    monitor(projects, results, args.wait_seconds)
    print(json.dumps({'summary': results}), flush=True)
    if args.wait_seconds:
        return int(any(result['status'] != 'completed' or result.get('result') != result['expected'] for result in results))
    return int(any(result['status'] == 'incomplete' for result in results))


if __name__ == '__main__':
    sys.exit(main())
