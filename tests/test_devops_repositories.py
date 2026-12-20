import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock

from fastapi.testclient import TestClient
import httpx

from infraops.api import create_app
from infraops.chat import Intent
from infraops.devops_projects import DevOpsProjects
from infraops.runs import Runs


PROJECT = 'a0000000-0000-4000-8000-000000000001'
REPO = 'a0000000-0000-4000-8000-000000000002'
OTHER_REPO = 'a0000000-0000-4000-8000-000000000003'
APPROVAL = 'a0000000-0000-4000-8000-000000000004'
COMMIT = 'a' * 40
ACCESS = {'organization': 'example', 'pat': 'fake-credential'}


class RepositoryTests(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.runs = Runs(Path(directory.name) / 'test.db', Path.cwd())
        self.infer = Mock()
        self.calls = []
        self.environments = None
        self.recent_build = {'id': 21, 'status': 'completed', 'result': 'succeeded',
                             'definition': {'id': 5, 'name': 'Web Release'}, 'sourceBranch': 'refs/heads/main',
                             'repository': {'id': REPO}}
        self.preview = 'stages:\n- stage: Deploy\n  jobs:\n  - deployment: Release\n    environment: staging\n'
        self.transport = httpx.MockTransport(self.handle)
        self.client = TestClient(create_app(self.runs, infer=self.infer, projects_factory=
                                 lambda org, pat: DevOpsProjects(org, pat, transport=self.transport)),
                                 base_url='http://localhost')

    def handle(self, request):
        path = request.url.path.split('/_apis/', 1)[1]
        body = json.loads(request.content) if request.content else None
        self.calls.append((path, body, request.url.params))
        if path == 'build/builds/21/logs/7':
            return httpx.Response(200, text='AssertionError: demo check failed\nBearer private-bearer-value\nfake-credential',
                                  headers={'Content-Type': 'text/plain; charset=utf-8'})
        if path == 'pipelines/environments':
            if self.environments is None:
                return httpx.Response(403, json={'message': 'Forbidden'})
            return httpx.Response(200, json={'value': [{'id': index, 'name': name}
                for index, name in enumerate(self.environments, 1)]})
        if path.startswith('pipelines/environments/') and path.endswith('/environmentdeploymentrecords'):
            index = int(path.split('/')[2]) - 1
            return httpx.Response(200, json={'value': list(self.environments.values())[index]})
        definition = {'id': 5, 'name': 'Web Release', 'revision': 3, 'queueStatus': 'enabled',
                      'repository': {'id': REPO, 'type': 'TfsGit'}, 'process': {'yamlFilename': 'deploy.yml'},
                      'latestBuild': {'id': 21, 'status': 'completed', 'result': 'succeeded'}}
        project = {'id': PROJECT, 'name': 'student', 'state': 'wellFormed', 'visibility': 'private'}
        replies = {
            'projects': {'value': [project]},
            'git/repositories': {'value': [{'id': REPO, 'name': 'web', 'project': project, 'defaultBranch': 'refs/heads/main'}]},
            'build/definitions': {'value': [definition, {**definition, 'id': 6, 'repository': {'id': OTHER_REPO}}]},
            'build/definitions/5': definition,
            'build/builds': {'value': [self.recent_build]},
            'build/builds/99': {'id': 99, 'repository': {'id': OTHER_REPO}},
            'build/builds/21': {'id': 21, 'status': 'completed', 'result': 'failed', 'repository': {'id': REPO}},
            'build/builds/21/timeline': {'records': [{'type': 'Task', 'id': 'task', 'name': 'Test model',
                                                    'result': 'failed', 'errorCount': 1, 'log': {'id': 7}}]},
            'build/builds/21/logs': {'value': [{'id': 7, 'lineCount': 300}]},
            f'git/repositories/{REPO}/refs': {'value': [{'name': 'refs/heads/main', 'objectId': COMMIT}]},
            'pipelines/5/preview': {'finalYaml': self.preview},
            'pipelines/5/runs': {'id': 22, 'state': 'inProgress'},
        }
        return httpx.Response(200, json=replies[path])

    def chat(self, intent):
        self.infer.return_value = intent
        return self.client.post('/api/chat', json={'credentials': ACCESS,
            'messages': [{'role': 'user', 'text': 'Natural language request'}]})

    def test_lists_org_repos_and_scopes_builds_to_selected_repo(self):
        listing = self.chat(Intent(action='list_repos'))
        self.assertIn('student/web', listing.json()['reply'])
        result = self.client.post(f'/api/devops/projects/{PROJECT}/repositories/{REPO}/query', json=ACCESS).json()
        self.assertEqual([row['id'] for row in result['pipelines']], [5])
        self.assertEqual(result['builds'][0]['result'], 'succeeded')
        build_query = next(params for path, _, params in self.calls if path == 'build/builds')
        self.assertEqual(build_query['repositoryId'], REPO)
        self.assertEqual(build_query['repositoryType'], 'TfsGit')
        wrong_repo = self.chat(Intent(action='repo_status', repository='web', build_id=99))
        self.assertEqual(wrong_repo.status_code, 400)

    def test_deployment_requires_review_and_pins_branch_commit_and_version(self):
        response = self.chat(Intent(action='deploy_repo', project='student', repository='web', pipeline='Web Release')).json()
        self.assertIn('Environments: staging', response['reply'])
        self.assertIn(COMMIT, response['reply'])
        self.assertFalse(any(path == 'pipelines/5/runs' for path, _, _ in self.calls))
        token = {**ACCESS, 'token': response['confirmation']}
        confirmed = self.client.post('/api/chat/confirm', json=token).json()
        self.assertEqual(confirmed['build_id'], 22)
        self.assertTrue(confirmed['watch_build'])
        requests = [(body, params) for path, body, params in self.calls if path == 'pipelines/5/runs']
        self.assertEqual(len(requests), 1)
        payload, params = requests[0]
        self.assertFalse(payload['previewRun'])
        self.assertEqual(payload['resources']['repositories']['self'], {'refName': 'refs/heads/main', 'version': COMMIT})
        self.assertEqual(params['pipelineVersion'], '3')
        self.assertEqual(self.client.post('/api/chat/confirm', json=token).status_code, 400)

    def test_rejects_ci_only_pipeline_and_changed_deployment_preview(self):
        intent = Intent(action='deploy_repo', repository='web', pipeline_id=5)
        valid = self.preview
        self.preview = 'jobs:\n- job: CI\n  steps: []\n'
        self.assertIn('no deployment job', self.chat(intent).json()['detail'])
        self.preview = valid
        proposal = self.chat(intent).json()
        self.preview = valid.replace('staging', 'production')
        response = self.client.post('/api/chat/confirm', json={**ACCESS, 'token': proposal['confirmation']})
        self.assertIn('changed since review', response.json()['detail'])
        self.assertFalse(any(path == 'pipelines/5/runs' for path, _, _ in self.calls))

    def test_requested_environment_must_match_pipeline(self):
        result = self.chat(Intent(action='deploy_repo', repository='web', pipeline_id=5, environment='production')).json()
        self.assertIn('targets staging', result['reply'])
        self.assertNotIn('confirmation', result)

    def test_ci_proposal_and_confirmation_preview_manual_gate(self):
        self.preview = ('jobs:\n- job: Review\n  pool: server\n  steps:\n  - task: ManualValidation@1\n'
                        '- job: Test\n  steps: []\n')
        proposal = self.chat(Intent(action='run_repo_ci', project='student', repository='web')).json()
        self.assertIn('manual validation', proposal['reply'])
        self.assertEqual(proposal['confirmation_label'], 'Approve and queue CI')
        previews = [(body, params) for path, body, params in self.calls if path == 'pipelines/5/preview']
        self.assertEqual(len(previews), 1)
        payload, params = previews[0]
        self.assertTrue(payload['previewRun'])
        self.assertEqual(payload['resources']['repositories']['self'], {'refName': 'refs/heads/main', 'version': COMMIT})
        self.assertEqual(params['pipelineVersion'], '3')
        self.assertFalse(any(path == 'pipelines/5/runs' for path, _, _ in self.calls))
        approved = self.client.post('/api/chat/confirm', json={**ACCESS, 'token': proposal['confirmation']}).json()
        self.assertEqual(approved['build_id'], 22)
        self.assertTrue(approved['show_run_logs'])
        self.assertIn('Human approval', approved['reply'])

    def test_logs_are_bounded_and_credentials_are_not_returned(self):
        response = self.chat(Intent(action='build_logs', repository='web', build_id=21))
        output = response.json()
        self.assertEqual(output['logs'][0]['name'], 'Test model')
        self.assertIn('AssertionError', output['logs'][0]['text'])
        self.assertNotIn(ACCESS['pat'], response.text)
        self.assertNotIn('private-bearer-value', response.text)
        query = next(params for path, _, params in self.calls if path == 'build/builds/21/logs/7')
        self.assertEqual(query['startLine'], '180')

    def test_repository_status_separates_build_and_environment_results(self):
        self.recent_build['result'] = 'failed'
        self.environments = {'Production': [{'id': 1, 'definition': {'id': 5}, 'owner': {'id': 20},
            'queueTime': '2026-01-01T00:00:00Z', 'result': 'succeeded'}],
            'Staging': [{'id': 2, 'definition': {'id': 5}, 'owner': {'id': 21},
                'queueTime': '2026-01-02T00:00:00Z', 'result': 'canceled'}]}
        result = self.client.post(f'/api/devops/projects/{PROJECT}/repository-status/query', json=ACCESS).json()
        repo = result['repositories'][0]
        self.assertEqual(repo['latest_build']['result'], 'failed')
        self.assertEqual([(row['environment'], row['status']) for row in repo['deployments']],
                         [('Staging', 'stopped'), ('Production', 'deployed')])

    def test_missing_environment_access_preserves_build_status(self):
        result = self.client.post(f'/api/devops/projects/{PROJECT}/repository-status/query', json=ACCESS).json()
        self.assertEqual(result['deployment_history'], 'unavailable')
        self.assertEqual(result['repositories'][0]['latest_build']['result'], 'succeeded')
        self.assertEqual(result['repositories'][0]['deployments'], [])

    def test_session_restores_run_approval_and_completion_logs(self):
        original = self.handle
        completed = False
        changes = []

        def handle(request):
            path = request.url.path.split('/_apis/', 1)[1]
            if path == 'build/builds/21':
                return httpx.Response(200, json={'id': 21, 'status': 'completed' if completed else 'inProgress',
                                      'result': 'failed' if completed else None})
            if path == 'build/builds/21/timeline' and not completed:
                return httpx.Response(200, json={'records': [{'identifier': APPROVAL, 'name': 'Review repository build',
                                              'type': 'Task', 'state': 'inProgress'}]})
            if path == 'pipelines/approvals' and request.method == 'GET':
                self.assertEqual(request.url.params['approvalIds'], APPROVAL)
                return httpx.Response(200, json={'value': [{'id': APPROVAL, 'status': 'pending'},
                                               {'id': OTHER_REPO, 'status': 'pending'}]})
            if path == 'pipelines/approvals' and request.method == 'PATCH':
                changes.extend(json.loads(request.content))
                return httpx.Response(200, json={'value': [{'id': APPROVAL, 'status': 'approved'}]})
            return original(request)

        self.transport.handler = handle
        login = self.client.post('/api/devops/session', json=ACCESS)
        self.assertIn('HttpOnly', login.headers['set-cookie'])
        self.assertNotIn(ACCESS['pat'], login.text + login.headers['set-cookie'])
        self.assertEqual(self.client.get('/api/devops/session').json()['organization'], 'example')
        watch_path = f'/api/chat/projects/{PROJECT}/builds/21?project_name=student&completed_logs=true&track=true'
        pending = self.client.post(watch_path).json()
        self.assertEqual([row['id'] for row in pending['approvals']], [APPROVAL])
        self.assertEqual(self.client.get('/api/devops/session').json()['watches'][0]['build_id'], 21)
        decision_path = f'/api/devops/projects/{PROJECT}/builds/21/approvals/'
        self.assertEqual(self.client.post(decision_path + OTHER_REPO, json={'decision': 'approved'}).status_code, 400)
        self.assertEqual(changes, [])
        self.assertEqual(self.client.post(decision_path + APPROVAL, json={'decision': 'approved'}).json()['status'], 'approved')
        self.assertEqual(changes[0]['approvalId'], APPROVAL)
        completed = True
        result = self.client.post(watch_path).json()
        self.assertIn('AssertionError', result['logs'][0]['text'])
        self.assertEqual(self.client.post(watch_path).json(), result)
        self.client.post('/api/devops/session/disconnect')
        self.assertEqual(self.client.post(watch_path).status_code, 401)
