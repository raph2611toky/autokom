"""Regression: the actually resolved domains endpoint must supply DNS before verification."""
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4
from django.test import SimpleTestCase, override_settings
from django.urls import resolve
from rest_framework.exceptions import NotFound
from apps.deployments.domains.models import Domain
from apps.deployments.domains.views import DomainListAPIView
from apps.deployments.runs.autokom_socket import AutokomControlUnavailable


@override_settings(ROOT_URLCONF='config.urls')
class DnsGuideRouteTests(SimpleTestCase):
    def setUp(self):
        self.project, self.env = uuid4(), uuid4()
        self.request = SimpleNamespace(user=object())
        self.domain = Domain(id=uuid4(), hostname='atelier.example.org',
                             domain_type=Domain.Type.CUSTOM, status=Domain.Status.PENDING)
        # No DNS resolution and no database access. Keep the real summary/HMAC.
        self.domain._state.fields_cache['environment'] = SimpleNamespace(wireguard_only=False)
        self.environment = Mock()
        self.environment.domains.order_by.return_value = [self.domain]
        self.route = resolve(f'/api/projects/{self.project}/environments/{self.env}/domains/')

    def response(self):
        return self.route.func.cls().get(self.request, **self.route.kwargs)

    @patch('apps.deployments.domains.services.request_control')
    @patch('apps.projects.environments.views.get_environment')
    def test_pending_domain_returns_ingress_and_txt_without_dns(self, access, control):
        access.return_value = (None, self.environment)
        control.return_value = {'ready': False, 'ingress_ipv4': '203.0.113.19',
                                'managed_suffix': 'auto.example.org', 'dns_zone': 'example.org',
                                'private_key': 'never-return-this'}
        response = self.response()
        self.assertEqual(response.status_code, 200)
        data = response.data['data']
        self.assertEqual(data['dns_setup'], {key: control.return_value[key] for key in
                         ('ready', 'ingress_ipv4', 'managed_suffix', 'dns_zone')})
        domain = data['domains'][0]
        self.assertEqual(domain['status'], 'PENDING')
        self.assertFalse(domain['verified'])
        self.assertFalse(domain['https'])
        self.assertEqual(domain['verification']['hostname'], '_autokom-challenge.atelier.example.org')
        self.assertRegex(domain['verification']['value'], r'^autokom-verification=[0-9a-f]{64}$')
        access.assert_called_once_with(self.request.user, self.project, self.env)
        control.assert_called_once_with('domain.config.check', {}, timeout=10)

    @patch('apps.deployments.domains.services.request_control', side_effect=AutokomControlUnavailable())
    @patch('apps.projects.environments.views.get_environment')
    def test_broker_outage_keeps_domain_list_available(self, access, control):
        access.return_value = (None, self.environment)
        response = self.response()
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.data['data']['dns_setup'])
        self.assertEqual(len(response.data['data']['domains']), 1)

    @patch('apps.deployments.domains.services.request_control')
    @patch('apps.projects.environments.views.get_environment', side_effect=NotFound())
    def test_unauthorized_project_never_reads_broker(self, access, control):
        self.assertEqual(self.response().status_code, 404)
        control.assert_not_called()

    @patch('apps.deployments.domains.services.request_control')
    @patch('apps.deployments.domains.views.get_environment')
    @patch('apps.deployments.domains.views.Domain.objects')
    def test_secondary_view_uses_same_public_setup(self, objects, access, control):
        access.return_value = (None, self.environment)
        objects.filter.return_value.order_by.return_value = [self.domain]
        control.return_value = {'ready': True, 'ingress_ipv4': '203.0.113.19'}
        response = DomainListAPIView().get(self.request, self.project, self.env)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['data']['dns_setup'], control.return_value)
