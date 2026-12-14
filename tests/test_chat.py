import base64
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock

from fastapi.testclient import TestClient

from infraops.api import create_app
from infraops.chat import Intent, build_summary
from infraops.devops_projects import DevOpsProjects
from infraops.runs import Runs
from pipeline.compile_allocation import compile_allocation


ACCESS = {'organization': 'example', 'pat': 'fake-credential'}


class ChatTests(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.runs = Runs(Path(directory.name) / 'db.sqlite', Path.cwd())
        self.infer = Mock()
        self.projects = Mock(organization='example', validate_name=DevOpsProjects.validate_name)
        self.factory = Mock(return_value=self.projects)
        self.client = TestClient(create_app(self.runs, projects_factory=self.factory, infer=self.infer),
                                 base_url='http://localhost')

    def send(self, text, credentials=None, history=(), selected_run_id=None):
        return self.client.post('/api/chat', json={'messages': [*history, {'role': 'user', 'text': text}],
                                                  'credentials': credentials, 'selected_run_id': selected_run_id})

    def test_demo_and_follow_up_status(self):
        self.infer.side_effect = [Intent(action='sample'), Intent(action='workflow_status')]
        start = self.send('Run the mock Terraform demo').json()
        self.assertTrue(start['watch_run'])
        self.assertEqual(self.runs.get(start['run_id'])['status'], 'succeeded')
        history = [{'role': 'assistant', 'text': start['reply']}]
        status = self.send('How did it go?', history=history).json()
        self.assertIn('succeeded', status['reply'])
        self.assertIn('233.60', status['reply'])
        self.assertEqual([entry.role for entry in self.infer.call_args.args[0]], ['assistant', 'user'])

    def test_azure_mutation_requires_single_use_confirmation(self):
        self.infer.return_value = Intent(action='create_project', project='Chat Example')
        self.projects.create_project.return_value = {'status': 'ready', 'project': {'url': 'https://dev.azure.com/example'}}
        self.assertTrue(self.send('Create Chat Example').json()['connect'])
        pending = self.send('Create Chat Example', ACCESS).json()
        self.projects.create_project.assert_not_called()
        self.assertNotIn(ACCESS['pat'], str(self.infer.call_args))
        payload = {**ACCESS, 'token': pending['confirmation']}
        accepted = self.client.post('/api/chat/confirm', json=payload)
        self.assertIn('idle', accepted.json()['reply'])
        self.projects.queue_allocation.assert_not_called()
        self.assertEqual(self.client.post('/api/chat/confirm', json=payload).status_code, 400)
        self.projects.create_project.assert_called_once_with('Chat Example', approved=True)

    def test_review_then_build_exact_manifest_once(self):
        self.infer.return_value = Intent(action='sample')
        run_id = self.send('Run the sample').json()['run_id']
        self.infer.return_value = Intent(action='prepare_build', project='Chat Example')
        project_id = 'a0000000-0000-4000-8000-000000000001'
        self.projects.list_projects.return_value = [{'id': project_id, 'name': 'Chat Example', 'state': 'wellFormed'}]
        target = {'project_id': project_id, 'project': 'Chat Example', 'pipeline': 'InfraOps Approved Allocation',
                  'commit': 'a' * 40}
        self.projects.build_target.return_value = target
        self.projects.queue_allocation.return_value = {'build_id': 13, 'build_url': 'https://dev.azure.com/example'}
        pending = self.send('Build it in Chat Example', ACCESS, selected_run_id=run_id).json()
        second = self.send('Build it in Chat Example', ACCESS, selected_run_id=run_id).json()
        self.projects.queue_allocation.assert_not_called()
        self.assertEqual(len(pending['manifest']['virtual_machines']), 3)
        self.assertEqual(len({vm['name'] for vm in pending['manifest']['virtual_machines']}), 3)
        raw = self.client.get(f'/api/runs/{run_id}/manifest').content
        self.assertEqual(json.loads(raw), pending['manifest'])
        self.assertEqual(hashlib.sha256(raw).hexdigest(), pending['sha256'])
        response = self.client.post('/api/chat/confirm', json={**ACCESS, 'token': pending['confirmation']})
        self.assertEqual(response.json()['build_id'], 13)
        self.projects.queue_allocation.assert_called_once_with(target, base64.b64encode(raw).decode(), pending['sha256'])
        self.assertEqual(self.client.post('/api/chat/confirm', json={**ACCESS, 'token': second['confirmation']}).status_code, 400)
        self.assertEqual(self.runs.get(run_id)['approved_build']['manifest'], pending['manifest'])
        with TemporaryDirectory() as directory:
            build_dir = Path(directory)
            compile_allocation(base64.b64encode(raw).decode(), pending['sha256'], build_dir)
            self.assertEqual((build_dir / 'approved-allocation.json').read_bytes(), raw)
            resources = json.loads((build_dir / 'terraform/main.tf.json').read_text())['resource']['terraform_data']
            self.assertEqual([entry['input'] for entry in resources.values()], pending['manifest']['virtual_machines'])
            with self.assertRaisesRegex(ValueError, 'approved SHA-256'):
                compile_allocation(base64.b64encode(raw + b' ').decode(), pending['sha256'], build_dir)

    def test_matching_credential_is_rejected_before_inference(self):
        response = self.send(f'My PAT is {ACCESS["pat"]}', ACCESS)
        self.assertEqual(response.status_code, 422)
        self.assertNotIn(ACCESS['pat'], response.text)
        self.infer.assert_not_called()

    def test_pending_human_approval_is_visible_in_chat(self):
        result = build_summary('Chat Example', {'name': 'Allocation', 'id': 4, 'status': 'inProgress', 'result': None,
            'stages': [{'name': 'Review allocation before build', 'type': 'Job', 'state': 'inProgress'}]})
        self.assertIn('Waiting for human approval', result)
