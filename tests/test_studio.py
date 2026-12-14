import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

from infraops.agents import AgentDecision, Team
from infraops.api import create_app
from infraops.chat import Intent
from infraops.runs import Runs
from infraops.trace_export import trace_payload


ROOT = Path(__file__).resolve().parents[1]


def events(response):
    return [json.loads(line.removeprefix('data: ')) for line in response.text.splitlines()
            if line.startswith('data: ') and '"stamp"' in line]


class StudioTests(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.runs = Runs(Path(directory.name) / 'studio.sqlite', ROOT)
        self.runs.team = Team(reason=lambda _: (AgentDecision(summary='Reviewed'), None))
        self.azure = Mock(organization='example')
        self.azure.list_projects.return_value = []
        self.azure.validate_name.return_value = 'Demo'
        self.client = TestClient(create_app(self.runs, projects_factory=lambda *_: self.azure,
                                           infer=lambda _: Intent(action='create_project', project='Demo')),
                                 base_url='http://localhost')

    def test_records_and_reconnects_from_last_event_id(self):
        started = self.client.post('/api/runs', json={'module': 'examples/compute', 'workloads': [
            {'name': 'demo', 'vcpus': 2, 'memory_gib': 4}]}).json()
        path = f"/api/studio/{started['id']}/events"
        stream = self.client.get(path)
        observed = events(stream)
        self.assertIn('event: closed', stream.text)
        self.assertEqual(observed[0]['type'], 'workflow_queued')
        self.assertEqual(observed[-1]['type'], 'workflow_finished')
        self.assertIn('tool_invocation', {event['type'] for event in observed})
        self.assertTrue(any(event.get('recipient') == 'retrieval' and event['type'] == 'agent_skipped' for event in observed))
        middle = len(observed) // 2
        resume = self.client.get(path, headers={'Last-Event-ID': str(observed[middle]['id'])})
        self.assertEqual(events(resume), observed[middle + 1:])

    def test_explicit_reject_consumes_approval_without_running_azure(self):
        self.client.post('/api/devops/session', json={'organization': 'example', 'pat': 'fake-credential'})
        studio_id = '1' * 32
        result = self.client.post('/api/chat', json={'messages': [{'role': 'user', 'text': 'Create Demo project'}],
                                                     'studio_hint': studio_id}).json()
        self.assertEqual(result['studio_id'], studio_id)
        post = {'token': result['confirmation']}
        rejection = self.client.post('/api/chat/confirm', json={**post, 'approved': False})
        self.assertEqual(rejection.status_code, 200)
        self.assertEqual(self.client.post('/api/chat/confirm', json=post).status_code, 400)
        self.azure.create_project.assert_not_called()
        audit = events(self.client.get(f"/api/studio/{result['studio_id']}/events"))
        self.assertTrue(any(event['type'] == 'delegation' for event in audit))
        self.assertEqual(audit[-1]['outcome'], 'rejected')
        self.assertNotIn(post['token'], json.dumps(audit))
        self.assertNotIn('fake-credential', json.dumps(audit))

    def test_langsmith_export_nests_calls_with_sanitized_payloads(self):
        self.runs.team = Team(reason=lambda _: (AgentDecision(summary='private model response'), 7),
                              judge=lambda _: ({'verdict': 'pass', 'groundedness': 4, 'completeness': 5,
                                                'summary': 'private judge explanation'}, 9))
        with patch.dict(os.environ, {'INFRA_LANGSMITH_EXPORT': '1', 'LANGSMITH_API_KEY': 'fake-api-key',
                                     'INFRA_LLM_JUDGE_ENABLED': '1'}):
            with patch('infraops.trace_export.Client') as factory:
                run = self.client.post('/api/runs', json={'module': 'examples/compute', 'workloads': [
                    {'name': 'private-workload', 'vcpus': 2, 'memory_gib': 4}]}).json()
        submitted = [call.kwargs for call in factory.return_value.create_run.call_args_list]
        self.assertGreater(len(submitted), 10)
        root = next(item for item in submitted if item['name'] == 'Terraform workflow')
        self.assertEqual(root['id'].hex, run['id'])
        supervisor = next(item for item in submitted if item['name'] == 'Supervisor')
        self.assertEqual(supervisor['parent_run_id'], root['id'])
        model = next(item for item in submitted if item['name'] == 'Ollama structured inference')
        self.assertIn(model['parent_run_id'], {item['id'] for item in submitted if item['run_type'] == 'chain'})
        self.assertIsNotNone(model['end_time'])
        self.assertEqual(model['outputs']['tokens'], 7)
        self.assertTrue(model['outputs']['schema_valid'])
        self.assertEqual(model['outputs']['verdict'], 'accept')
        judge = next(item for item in submitted if item['name'] == 'LLM judge')
        self.assertEqual(judge['parent_run_id'], root['id'])
        self.assertEqual(judge['outputs']['groundedness'], 4)
        self.assertEqual(judge['outputs']['completeness'], 5)
        self.assertEqual(judge['outputs']['summary'], 'private judge explanation')
        self.assertEqual(model['outputs']['summary'], 'private model response')
        self.assertIn('objective', model['inputs'])
        self.assertEqual(supervisor['outputs']['decision']['summary'], 'private model response')
        extract = next(item for item in submitted if item['name'] == 'Extract Terraform modules')
        self.assertIn('inventory', extract['outputs'])
        self.assertEqual(extract['inputs']['request']['workloads'][0]['name'], 'private-workload')
        self.assertNotIn('fake-api-key', str(submitted))

    def test_step_payloads_and_judge_are_available_in_sqlite(self):
        judge = Mock(return_value=({'verdict': 'needs_review', 'groundedness': 4, 'completeness': 3,
                                   'summary': 'The answer omits a sizing trade-off.'}, 12))
        self.runs.team = Team(reason=lambda _: (AgentDecision(summary='Reviewed'), 7), judge=judge)
        with patch.dict(os.environ, {'INFRA_LLM_JUDGE_ENABLED': '1'}):
            run = self.client.post('/api/runs', json={'module': 'examples/compute', 'workloads': [
                {'name': 'demo', 'vcpus': 2, 'memory_gib': 4}]}).json()
        rows = self.runs.studio.events(run['id'], 0)
        judge.assert_called_once()
        tool = next(row for row in rows if row['type'] == 'tool_invocation')
        self.assertIn('objective', tool['input'])
        tool_result = next(row for row in rows if row['type'] == 'tool_finished')
        self.assertEqual(tool_result['output']['summary'], 'Reviewed')
        stage = next(row for row in rows if row['type'] == 'stage_data')
        self.assertIn('request', stage['input'])
        self.assertIn('inventory', stage['output'])
        result = next(row for row in rows if row['type'] == 'judge_finished')
        self.assertEqual(result['output']['groundedness'], 4)
        self.assertEqual(self.runs.get(run['id'])['status'], 'succeeded')

    def test_trace_export_omits_sensitive_fields_and_configured_key(self):
        with patch.dict(os.environ, {'LANGSMITH_API_KEY': 'sample-key-value'}):
            data = trace_payload({'request': {'message': 'Key was sample-key-value', 'pat': 'short-secret'},
                                  'log_evidence': ['raw log'], 'system_prompt': 'private prompt'})
        self.assertEqual(data, {'request': {'message': 'Key was [redacted]'}})
