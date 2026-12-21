"""Custom domains must not claim infrastructure hostnames through the add-domain API."""
from types import SimpleNamespace
from unittest.mock import patch
from django.test import SimpleTestCase, override_settings
from rest_framework.exceptions import ValidationError
from apps.deployments.domains.services import claim_domain
from apps.deployments.domains.models import Domain


@override_settings(AUTOKOM_BASE_DOMAIN='ikom.mg', AUTOKOM_MANAGED_DOMAIN_SUFFIX='auto.ikom.mg',
                   AUTOKOM_PLATFORM_PREPROD=False)
class CustomDomainReservationTests(SimpleTestCase):
    @patch('apps.deployments.domains.services.get_environment')
    def test_infrastructure_zone_is_not_a_custom_domain(self, environment):
        environment.return_value = (SimpleNamespace(), SimpleNamespace(kind='PRODUCTION'))
        for host in ('grafana.ikom.mg', 'jenkins.ikom.mg', 'hooks.ikom.mg', 'ikom.mg'):
            with self.subTest(host=host), self.assertRaises(ValidationError):
                claim_domain(None, None, None, host, Domain.Type.CUSTOM)
