"""Offline tests: no host network or firewall changes."""
import json
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
import autokom_egress as eg
import autokom_internal_ingress as ingress

NAME='autokom-'+'c'*20
PRIVATE='autokom-'+'d'*20
EGRESS=eg.network_name('e'*20)
ROOT=Path(__file__).resolve().parents[1]

def network():
    return {'Name':EGRESS,'Id':'egress-id','Internal':False,'Driver':'bridge','EnableIPv6':False,
            'Options':{'com.docker.network.bridge.name':eg.bridge_name(EGRESS),
                       'com.docker.network.bridge.enable_ip_masquerade':'true',
                       'com.docker.network.bridge.enable_icc':'false'},
            'Labels':{eg.LABEL:EGRESS}}

class EgressTests(TestCase):
    def test_prepare_requires_policy_and_creates_only_named_bridge(self):
        calls=[]
        def execute(argv,**kw):
            calls.append(argv)
            if argv[:2]==['docker','version']:return '29.1.0'
            if argv[:2]==['systemctl','show']:return 'autokom-egress-policy.service' 
            if argv[:3]==['docker','network','inspect']:return json.dumps([network()])
            return ''
        with patch.object(eg.Path,'is_file',return_value=False):
            with self.assertRaisesRegex(ValueError,'SETUP_REQUIRED'):
                eg.prepare(EGRESS,execute,None)
        self.assertFalse(calls)
        with patch.object(eg.Path,'is_file',return_value=True):
            eg.prepare(EGRESS,execute,lambda *a,**k:SimpleNamespace(returncode=1))
        self.assertLess(calls.index(['systemctl','start','autokom-egress-policy.service']),next(i for i,x in enumerate(calls) if x[:3]==['docker','network','create']))
        create=next(x for x in calls if x[:3]==['docker','network','create'])
        self.assertIn('--ipv6=false',create)
        self.assertIn(EGRESS,create)
        self.assertNotIn('--internal',create)

    def test_reject_wrong_network_label_and_ipv6(self):
        for key,value in [('EnableIPv6',True),('Labels',{}),('Options',{}),('Internal',True)]:
            doc=network();doc[key]=value
            self.assertFalse(eg.validate_network(doc,EGRESS))

    def test_ingress_only_uses_private_address_and_rejects_unknown_side_network(self):
        private={'Name':PRIVATE,'Id':'private-id','Internal':True,'Driver':'bridge','IPAM':{'Config':[{'Subnet':'172.24.0.0/24'}]}}
        attachments={PRIVATE:{'NetworkID':'private-id','IPAddress':'172.24.0.2'},EGRESS:{'NetworkID':'egress-id','IPAddress':'172.25.0.2'}}
        def execute(argv,**kw):
            if argv[:3]==['docker','network','inspect']:
                return json.dumps([private if argv[3]==PRIVATE else network()])
            return json.dumps(attachments)
        self.assertEqual(ingress.container_ipv4(NAME,PRIVATE,execute,egress_network=EGRESS),'172.24.0.2')
        with self.assertRaises(ingress.IngressError):
            ingress.container_ipv4(NAME,PRIVATE,execute)
        attachments['bridge']={'NetworkID':'untrusted','IPAddress':'172.17.0.5'}
        with self.assertRaises(ingress.IngressError):
            ingress.container_ipv4(NAME,PRIVATE,execute,egress_network=EGRESS)

    def test_firewall_scope_and_startup_order(self):
        nft=(ROOT/'scripts/network/autokom-egress.nft').read_text()
        self.assertIn('169.254.0.0/16',nft)
        self.assertIn('iifname "ake-*" drop',nft)
        self.assertIn('oifname "ake-*" drop',nft)
        self.assertIn('meta nfproto ipv6 drop',nft)
        self.assertNotIn('flush ruleset',nft)
        self.assertIn('Before=docker.service',(ROOT/'scripts/network/autokom-egress-policy.service').read_text())
        self.assertIn('Requires=autokom-egress-policy.service',(ROOT/'scripts/network/docker-egress.conf').read_text())
        broker=(ROOT/'scripts/lib/autokom_platform_broker.py').read_text()
        self.assertIn('gw-priority=1',broker)
        self.assertIn('egress_network=egress_name',broker)
