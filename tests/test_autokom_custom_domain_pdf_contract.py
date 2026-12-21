"""External domain verification and ACME contract, without touching DNS or services."""
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch
import autokom_platform_broker as broker


class CustomDomainPdfContract(TestCase):
    def test_external_dns_accepts_only_correct_a_and_txt(self):
        host = 'www.example.org'
        token = 'a' * 64
        runtime = {'AUTOKOM_INGRESS_IPV4': '203.0.113.19'}
        for a, txt, expected in ((['203.0.113.19'], ['autokom-verification='+token], True),
                                  (['203.0.113.20'], ['autokom-verification='+token], False),
                                  (['203.0.113.19'], ['autokom-verification='+'b'*64], False)):
            with self.subTest(expected=expected,a=a,txt=txt), \
                 patch.object(broker, '_runtime_dns_env', return_value=runtime), \
                 patch.object(broker, '_dig', side_effect=lambda kind, name: a if kind == 'A' else txt) as dig:
                if expected:
                    self.assertTrue(broker._check_dns(host, token, False)['verified'])
                    dig.assert_any_call('A', host)
                    dig.assert_any_call('TXT', '_autokom-challenge.' + host)
                else:
                    with self.assertRaises(broker.BrokerError):
                        broker._check_dns(host, token, False)

    def test_external_acme_uses_http01_without_cloudflare_credentials(self):
        with patch.object(broker, '_usable_customer_certificate', side_effect=[False, True]), \
             patch.object(broker, '_runtime_dns_env', return_value={'AUTOKOM_ACME_EMAIL':'ops@example.org'}), \
             patch.object(broker, '_cloudflare_settings') as cloud, \
             patch.object(broker, 'run') as command:
            self.assertEqual(broker._issue_customer_certificate('example.org', managed=False), 'http01')
            argv = command.call_args.args[0]
            self.assertIn('--webroot', argv)
            self.assertIn('example.org', argv)
            self.assertNotIn('--dns-cloudflare', argv)
            cloud.assert_not_called()
