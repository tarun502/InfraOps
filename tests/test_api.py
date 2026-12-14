from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

from infraops.api import create_app
from infraops.planning import RunRequest
from infraops.runs import Runs, now


REQUEST = {'workloads': [{'name': 'service', 'vcpus': 2, 'memory_gib': 4}]}


class ApiTests(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = Path(directory.name) / 'runs.sqlite'
        self.runs = Runs(self.db, Path.cwd())
        self.devops = Mock(base='https://dev.azure.com/test/project', definition=2)
        self.client = TestClient(create_app(self.runs, lambda: self.devops), base_url='http://localhost')

    def test_dashboard_and_mock_workflow_roundtrip(self):
        self.assertIn('Infrastructure command centre', self.client.get('/').text)
        self.assertEqual(self.client.get('/assets/dashboard.js').status_code, 200)
        response = self.client.post('/api/runs', json=REQUEST)
        self.assertEqual(response.status_code, 202)
        run_id = response.json()['id']
        run = self.client.get(f'/api/runs/{run_id}').json()
        self.assertEqual(run['status'], 'succeeded')
        self.assertEqual(Runs(self.db, Path.cwd()).list()[0]['id'], run_id)
        export = self.client.get(f'/api/runs/{run_id}/allocation')
        self.assertIn('attachment', export.headers['Content-Disposition'])
        self.assertEqual(export.json()['allocations'][0]['sku'], 'Standard_B2s')
        self.devops.list_builds.assert_not_called()

    def test_failed_run_and_origin_validation(self):
        bad_origin = self.client.post('/api/runs', json=REQUEST, headers={'Origin': 'https://example.invalid'})
        self.assertEqual(bad_origin.status_code, 403)
        run_id = self.client.post('/api/runs', json={**REQUEST, 'module': '..'}).json()['id']
        run = self.client.get(f'/api/runs/{run_id}').json()
        self.assertEqual(run['status'], 'failed')
        self.assertEqual([stage['status'] for stage in run['stages']], ['failed'] + ['skipped'] * 4)
        self.assertEqual(self.client.get(f'/api/runs/{run_id}/allocation').status_code, 409)

    def test_live_requires_environment_opt_in(self):
        with patch.dict('os.environ', {'INFRA_ENABLE_LIVE': '0'}):
            run_id = self.client.post('/api/runs', json={**REQUEST, 'mode': 'live', 'validation': 'terraform'}).json()['id']
        self.assertIn('disabled', self.runs.get(run_id)['result']['error'])

    def test_uncertain_queue_can_be_reconciled_without_retrying_post(self):
        request = RunRequest(mode='live', validation='terraform', **REQUEST)
        run_id = self.runs.create(request)['id']
        self.runs.update(run_id, lambda run: run.update(status='succeeded', result={
            'inventory': [{'path': 'examples/compute'}], 'pipeline': {'status': 'not_queued'}}))
        self.devops.queue.side_effect = ValueError('timeout after sending request')
        branch = 'refs/heads/main'
        with self.assertRaisesRegex(ValueError, 'unconfirmed'):
            self.runs.queue(run_id, branch, True, self.devops)
        with self.assertRaisesRegex(ValueError, 'already exists'):
            self.runs.queue(run_id, branch, True, self.devops)
        self.devops.queue.assert_called_once_with(branch, module='examples/compute', approved=True)
        self.devops.get_build.return_value = {'id': 31, 'definition': 2, 'branch': branch, 'created': now(),
                                              'url': 'https://dev.azure.com/test/project/_build/results?buildId=31',
                                              'result': 'succeeded'}
        self.runs.reconcile(run_id, 31, self.devops)
        self.assertEqual(self.client.get(f'/api/devops/builds/31?run_id={run_id}').json()['id'], 31)
