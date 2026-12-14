from unittest import TestCase

import httpx

from infraops.azure import AzureCatalog, DevOps


class AzureTests(TestCase):
    def test_catalog_pages_and_excludes_subscription_restrictions(self):
        subscription = 'a0000000-0000-4000-8000-000000000000'
        calls = []

        def handler(request):
            calls.append(request)
            self.assertEqual(request.headers['authorization'], 'Bearer sample')
            base = {'resourceType': 'virtualMachines', 'locations': ['uksouth'], 'capabilities': [
                {'name': 'vCPUs', 'value': '8'}, {'name': 'vCPUsAvailable', 'value': '4'},
                {'name': 'MemoryGB', 'value': '16'}]}
            if len(calls) == 1:
                return httpx.Response(200, json={'value': [{**base, 'name': 'Unavailable', 'restrictions': [
                    {'type': 'Location', 'values': ['uksouth']}]}], 'nextLink': str(request.url) + '&page=2'})
            return httpx.Response(200, json={'value': [{**base, 'name': 'Available'}]})

        catalog = AzureCatalog(subscription, token_provider=lambda _: 'sample', transport=httpx.MockTransport(handler))
        self.assertEqual([(sku.name, sku.vcpus) for sku in catalog('uksouth')], [('Available', 4)])
        self.assertEqual(len(calls), 2)

    def test_devops_queue_is_approval_gated_and_timeline_normalized(self):
        requests = []

        def handler(request):
            requests.append(request)
            if request.url.path.endswith('/timeline'):
                return httpx.Response(200, json={'records': [{'type': 'Stage', 'name': 'Validate', 'result': 'succeeded'}]})
            build = {'id': 42, 'status': 'completed', 'result': 'succeeded'}
            return httpx.Response(200, json={'value': [build]} if 'queryOrder' in request.url.params else build)

        devops = DevOps('organization', 'Project name', 'sample', 7, transport=httpx.MockTransport(handler))
        with self.assertRaisesRegex(ValueError, 'explicit approval'):
            devops.queue('refs/heads/main')
        self.assertEqual(requests, [])
        self.assertEqual(devops.queue('refs/heads/main', approved=True)['id'], 42)
        self.assertEqual(requests[0].method, 'POST')
        self.assertEqual(devops.list_builds()[0]['id'], 42)
        self.assertEqual(devops.get_build(42)['stages'][0]['name'], 'Validate')
