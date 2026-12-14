import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from fastapi.testclient import TestClient
import httpx
import yaml

from infraops.api import create_app
from infraops.devops_projects import DevOpsProjects, PIPELINE, PIPELINE_YAML, SOURCE_ROOT, STARTER_FILES
from infraops.runs import Runs


PROJECT = 'a0000000-0000-4000-8000-000000000001'
OPERATION = 'a0000000-0000-4000-8000-000000000002'
REPOSITORY = 'a0000000-0000-4000-8000-000000000003'
COMMIT = 'a' * 40
NAME = 'Live Example'
ACCESS = {'organization': 'example', 'pat': 'test-token'}


class DevOpsProjectTests(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.calls = []
        self.build = {'id': 34, 'status': 'completed', 'result': 'succeeded', 'definition': {'id': 12}}
        self.project = {'id': PROJECT, 'name': NAME, 'state': 'wellFormed', 'visibility': 'private'}
        self.run_status = 200
        self.operation_status = 'succeeded'
        self.branch_commit = COMMIT
        self.transport = httpx.MockTransport(self.handle)
        storage = Runs(Path(directory.name) / 'runs.db', Path.cwd())
        self.client = TestClient(create_app(storage, projects_factory=self.factory), base_url='http://localhost')

    def factory(self, organization, pat):
        return DevOpsProjects(organization, pat, transport=self.transport)

    def handle(self, request):
        self.assertEqual(request.url.host, 'dev.azure.com')
        self.assertEqual(request.headers['authorization'], 'Basic OnRlc3QtdG9rZW4=')
        self.calls.append((request.method, request.url.path, json.loads(request.content) if request.content else None))
        path = request.url.path.split('/_apis/', 1)[1]
        if path == f'git/repositories/{REPOSITORY}/items':
            name = request.url.params['path'].lstrip('/')
            self.assertEqual(request.url.params['versionDescriptor.version'], self.branch_commit)
            return httpx.Response(200, json={'content': (SOURCE_ROOT / name).read_text(encoding='utf-8')})
        replies = {
            ('POST', 'projects'): (202, {'id': OPERATION}),
            ('GET', 'projects'): (200, {'value': [self.project]}),
            ('GET', f'operations/{OPERATION}'): (200, {'status': self.operation_status}),
            ('GET', f'projects/{NAME}'): (200, self.project),
            ('GET', f'projects/{PROJECT}'): (200, self.project),
            ('GET', f'git/repositories/{NAME}'): (200, {'id': REPOSITORY, 'name': NAME}),
            ('POST', f'git/repositories/{REPOSITORY}/pushes'): (201, {}),
            ('PATCH', f'git/repositories/{REPOSITORY}'): (200, {}),
            ('POST', 'pipelines'): (200, {'id': 12}),
            ('GET', 'pipelines'): (200, {'value': [{'name': PIPELINE, 'id': 12}]}),
            ('GET', 'build/definitions/12'): (200, {'revision': 2, 'repository': {'id': REPOSITORY, 'type': 'TfsGit'},
                                                   'process': {'yamlFilename': '/' + PIPELINE_YAML}}),
            ('GET', f'git/repositories/{REPOSITORY}/refs'): (200, {'value': [{'name': 'refs/heads/main', 'objectId': self.branch_commit}]}),
            ('POST', 'pipelines/12/runs'): (self.run_status, {'id': 34}),
            ('GET', 'build/builds'): (200, {'value': [self.build]}),
            ('GET', 'build/builds/34'): (200, self.build),
            ('GET', 'build/builds/34/timeline'): (200, {'records': [{'type': 'Stage', 'name': 'Validate'}]}),
        }
        code, body = replies[request.method, path]
        return httpx.Response(code, json=body)

    def test_create_private_project_seed_idle_pipeline_and_monitor(self):
        response = self.client.post('/api/devops/projects/create', json={**ACCESS, 'name': NAME, 'approved': True})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['status'], 'ready')
        self.assertEqual(response.json()['pipeline_id'], 12)
        self.assertFalse(any(path.endswith('/pipelines/12/runs') for _, path, _ in self.calls))
        self.assertNotIn(ACCESS['pat'], response.text)
        self.assertEqual(self.calls[0][2]['visibility'], 'private')
        changes = next(body for *_, body in self.calls if body and 'commits' in body)['commits'][0]['changes']
        self.assertEqual([change['item']['path'] for change in changes], [f'/{file}' for file in STARTER_FILES])
        self.assertIn('trigger: none', changes[0]['newContent']['content'])
        builds = self.client.post(f'/api/devops/projects/{PROJECT}/query', json=ACCESS).json()['builds']
        self.assertEqual(builds[0]['result'], 'succeeded')
        timeline = self.client.post(f'/api/devops/projects/{PROJECT}/builds/34/query', json=ACCESS).json()
        self.assertEqual(timeline['stages'][0]['name'], 'Validate')

    def test_approval_and_invalid_pat_do_not_call_azure(self):
        result = self.client.post('/api/devops/projects/create', json={**ACCESS, 'name': NAME})
        self.assertEqual(result.status_code, 400)
        secret = 'sensitive-' * 100
        result = self.client.post('/api/devops/projects/query', json={**ACCESS, 'pat': secret})
        self.assertEqual(result.status_code, 422)
        self.assertNotIn(secret, result.text)
        self.assertEqual(self.calls, [])

    def test_verified_target_is_pinned_and_changed_target_is_rejected(self):
        projects = self.factory('example', ACCESS['pat'])
        target = projects.build_target(projects.project(PROJECT))
        projects.check_build_target(target)
        build = projects.queue_allocation(target, 'encoded', 'digest')
        self.assertEqual(build['build_id'], 34)
        self.assertEqual(self.calls[-1][2]['resources']['repositories']['self']['version'], COMMIT)
        self.assertEqual(self.calls[-1][2]['templateParameters']['allocationBase64'], 'encoded')
        self.branch_commit = 'b' * 40
        with self.assertRaisesRegex(ValueError, 'target changed'):
            projects.check_build_target(target)

    def test_pending_project_never_starts_repository_setup_early(self):
        self.operation_status = 'inProgress'
        result = self.factory('example', ACCESS['pat']).create_project(NAME, approved=True, wait_seconds=0)
        self.assertEqual(result['operation_id'], OPERATION)
        self.assertEqual(len(self.calls), 2)

    def test_seeded_pipeline_requires_successful_human_approval(self):
        pipeline = yaml.safe_load((SOURCE_ROOT / PIPELINE_YAML).read_text(encoding='utf-8'))
        approval, build = pipeline['stages']
        self.assertEqual(pipeline['trigger'], 'none')
        self.assertEqual(approval['stage'], 'Approval')
        job, = approval['jobs']
        self.assertEqual(job['pool'], 'server')
        task, = job['steps']
        self.assertEqual(task['task'], 'ManualValidation@1')
        self.assertEqual(task['inputs']['onTimeout'], 'reject')
        self.assertGreater(job['timeoutInMinutes'], task['timeoutInMinutes'])
        self.assertIn('parameters.allocationSha256', task['inputs']['instructions'])
        self.assertEqual(build['dependsOn'], 'Approval')
        self.assertIn("eq(dependencies.Approval.result, 'Succeeded')", build['condition'])
