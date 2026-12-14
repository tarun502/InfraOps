import tempfile
import unittest
from pathlib import Path

from infraops.planning import RunRequest, allocate, eligible_skus, mock_catalog
from infraops.terraform import extract, static_diagnostics


class PlanningTests(unittest.TestCase):
    def test_nested_hcl_example(self):
        modules = extract(Path.cwd(), 'examples/compute')
        self.assertEqual(len(modules), 2)
        self.assertFalse(modules[0]['variables']['location']['required'])
        self.assertIn('terraform_data.allocation_metadata', modules[1]['resources'])
        self.assertEqual(static_diagnostics(modules), [])

    def test_json_missing_module_input(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'child').mkdir()
            (root / 'main.tf.json').write_text('{"module":{"demo":{"source":"./child"}}}')
            (root / 'child' / 'variables.tf').write_text('variable "password" { sensitive = true }')
            self.assertIn('requires password', static_diagnostics(extract(root, '.'))[0]['summary'])

    def test_invalid_hcl_and_workspace_escape(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'main.tf').write_text('not a block')
            with self.assertRaisesRegex(ValueError, 'invalid Terraform configuration'):
                extract(root, '.')
            with self.assertRaisesRegex(ValueError, 'escapes'):
                extract(root, '..')

    def test_budget_reserves_capacity_for_later_workloads(self):
        request = RunRequest(budget_usd='80.00', workloads=[
            {'name': 'web', 'vcpus': 2, 'memory_gib': 4},
            {'name': 'api', 'vcpus': 2, 'memory_gib': 4},
        ])
        options = eligible_skus(request, mock_catalog(request.region))
        plan = allocate(request, options, {'web': 'Standard_B2ms'})
        self.assertEqual(plan['monthly_usd'], '73.00')
        with self.assertRaisesRegex(ValueError, 'monthly USD budget'):
            allocate(request.model_copy(update={'budget_usd': 70}), options, {})
