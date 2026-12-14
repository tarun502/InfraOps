from pathlib import Path
from unittest import TestCase
from unittest.mock import patch
import subprocess

from infraops.planning import RunRequest
from infraops.workflow import Choice, STAGES, run_workflow


class WorkflowTests(TestCase):
    def setUp(self):
        self.request = RunRequest(workloads=[{'name': 'api', 'vcpus': 4, 'memory_gib': 8}])

    def test_mock_graph(self):
        events = []
        result = run_workflow(self.request, Path.cwd(), on_stage=lambda *event: events.append(event))
        self.assertNotIn('error', result)
        self.assertEqual(result['pipeline']['result'], 'succeeded')
        self.assertEqual([name for name, status, _ in events if status == 'succeeded'], list(STAGES))

    def test_advisor_cannot_invent_skus(self):
        request = self.request.model_copy(update={'advisor': 'ollama'})
        result = run_workflow(request, Path.cwd(), advisor=lambda *_: Choice(sku='invented', rationale='Test.'))
        self.assertIn('outside', result['error'])
        self.assertNotIn('allocation', result)

    def test_no_mock_catalog_fallback_for_live_request(self):
        request = self.request.model_copy(update={'mode': 'live', 'validation': 'terraform'})
        result = run_workflow(request, Path.cwd())
        self.assertIn('live Azure catalog', result['error'])
        self.assertNotIn('recommendations', result)

    @patch('infraops.validation.shutil.which', return_value='terraform.exe')
    @patch('infraops.validation.subprocess.run')
    def test_cli_validation_failure_halts_graph(self, run, _which):
        run.side_effect = [subprocess.CompletedProcess([], 0, stdout=''), subprocess.CompletedProcess(
            [], 1, stdout='{"valid":false,"diagnostics":[{"severity":"error","summary":"Check failed"}]}')]
        request = self.request.model_copy(update={'validation': 'terraform'})
        result = run_workflow(request, Path.cwd())
        self.assertEqual(result['validation']['diagnostics'][0]['summary'], 'Check failed')
        self.assertNotIn('pipeline', result)
        self.assertEqual([call.args[0][1] for call in run.call_args_list], ['init', 'validate'])
