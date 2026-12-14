from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from infraops.knowledge import Knowledge, pipeline_chunks, sanitize
from infraops.runs import Runs


class TestEmbeddings:
    def embed_query(self, text):
        return [1.0, float('network' in text.casefold()), float('compute' in text.casefold())]

    def embed_documents(self, texts):
        return [self.embed_query(text) for text in texts]


class KnowledgeTests(TestCase):
    def test_ingest_version_filter_remove_and_scope(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            first, second = root / 'first', root / 'second'
            first.mkdir()
            second.mkdir()
            tf = first / 'main.tf'
            tf.write_text('resource "terraform_data" "compute" { input = "never-index-this" }')
            (first / 'network.md').write_text('# Network\nUse private network endpoints.\ntoken: demo-secret')
            runs = Runs(root / 'state.sqlite', root)
            kb = Knowledge(runs, root=first, embeddings=TestEmbeddings())
            initial = kb.index()
            self.assertEqual(initial, kb.index())
            result = kb.search('terraform_data', kind='terraform')
            self.assertEqual(result['semantic'], 'available')
            self.assertEqual(len(result['sources']), 1)
            self.assertEqual(result['sources'][0].block, 'terraform_data.compute')
            self.assertNotIn('never-index-this', result['sources'][0].content)
            self.assertNotIn('demo-secret', kb.search('network', kind='documentation')['sources'][0].content)
            self.assertEqual(Knowledge(runs, root=second, embeddings=TestEmbeddings()).search('compute')['sources'], [])
            tf.write_text('resource "terraform_data" "revised" {}')
            kb.index()
            self.assertEqual(kb.search('terraform_data')['sources'][0].block, 'terraform_data.revised')
            kb.remove('main.tf')
            self.assertEqual(kb.search('terraform_data', kind='terraform')['sources'], [])
            self.assertEqual(kb.index()[0]['path'], 'network.md')

    def test_secret_redaction_preserves_useful_diagnostics(self):
        clean = sanitize('Error: missing file\nAuthorization: Basic sample\nprivate123', ['private123'])
        self.assertIn('missing file', clean)
        self.assertNotIn('Basic sample', clean)
        self.assertNotIn('private123', clean)

    def test_pipeline_indexes_task_and_environment_but_excludes_script_contents(self):
        chunks = list(pipeline_chunks('stages:\n- stage: CI\n  jobs:\n  - deployment: smoke\n    environment: staging\n'
                                     '    steps:\n    - task: DownloadPipelineArtifact@2\n'
                                     '    - bash: |\n        environment: scriptValue\n'))
        self.assertIn(('environment', 'staging'), [chunk[:2] for chunk in chunks])
        self.assertIn(('task', 'DownloadPipelineArtifact@2'), [chunk[:2] for chunk in chunks])
        self.assertNotIn('scriptValue', str(chunks))
