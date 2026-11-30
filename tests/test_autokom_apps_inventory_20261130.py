import json
import os
from pathlib import Path
import sys
import pytest
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts/lib'))
sys.path.insert(0, str(ROOT / 'scripts/ha'))
import autokom_apps_inventory as apps
import autokom_ha_teardown as teardown

ENV = '12f61633-1111-4444-8888-123456789abc'
RUN = '420d6111-a4e6-4b5c-8539-ecddd17577cc'
NAME = 'autokom-420d6111a4e64b5c8539'
DOMAIN = 'myportfolio.auto.ikom.mg'

@pytest.fixture
def local(tmp_path, monkeypatch):
    if os.geteuid() != 0: pytest.skip('runtime files require root ownership')
    root = tmp_path / 'runtime'; root.mkdir(mode=0o700)
    env = root / ENV; env.mkdir(mode=0o700)
    (root / f'domain-owner-{DOMAIN}.txt').write_text(ENV)
    (env / 'current.json').write_text(json.dumps({'environment_id': ENV, 'run_id': RUN, 'name': NAME, 'port': 12345, 'secret': 'NEVER_EXPOSE'}))
    monkeypatch.setattr(apps, 'primary_ip', lambda: '136.116.89.163')
    monkeypatch.setattr(apps, 'docker_inventory', lambda: {NAME: {'status':'running','health':None,'docker_ips':['172.26.0.2']}, 'autokom-aaaaaaaaaaaaaaaaaaaa': {'status':'exited','health':None,'docker_ips':[]}})
    return root

def test_inventory_joins_owner_and_active_release(local):
    doc = apps.collect(roots={'production':local})
    row, other = doc['applications']
    assert row['domain'] == DOMAIN and row['release'] == RUN and row['status'] == 'running'
    assert row['route'] == 'NOT_CHECKED' and row['local_port'] == 12345
    assert other['profile'] == 'untracked' and other['domain'] is None
    assert 'NEVER_EXPOSE' not in json.dumps(doc)

def test_verify_detects_lb_and_local_https(local, monkeypatch):
    monkeypatch.setattr(apps, 'dns_probe', lambda h, o: {'route':'GCP_LB','dns_ips':[apps.LB_IP]})
    monkeypatch.setattr(apps, 'https_probe', lambda h: 200)
    row = apps.collect(roots={'production':local}, verify=True)['applications'][0]
    assert row['route'] == 'GCP_LB' and row['local_https'] == 200

def test_private_never_publicly_probed(local, monkeypatch):
    (local/ENV/'preview-access.json').touch()
    def fail(*args): pytest.fail('private preview must not be probed')
    monkeypatch.setattr(apps,'dns_probe',fail); monkeypatch.setattr(apps,'https_probe',fail)
    assert apps.collect(roots={'production':local}, verify=True)['applications'][0]['route'] == 'PRIVATE'

def test_corrupt_state_is_not_reported_running(local):
    (local/ENV/'current.json').write_text('[]')
    doc = apps.collect(roots={'production':local})
    assert doc['applications'][0]['status'] == 'unknown' and doc['warnings']

def test_dns_main_and_ipv6_mixed(monkeypatch):
    def response(args, timeout):
        return ';; ->>HEADER<<- opcode: QUERY, status: NOERROR, id: 1\n' + (f'{DOMAIN}. 120 IN A 136.116.89.163\n' if args[-1] == 'A' else '')
    monkeypatch.setattr(apps, 'command', response)
    assert apps.dns_probe(DOMAIN, '136.116.89.163')['route'] == 'MAIN'
    monkeypatch.setattr(apps, 'command', lambda a,t: response(a,t) + (f'{DOMAIN}. 120 IN AAAA 2001:db8::1\n' if a[-1] == 'AAAA' else ''))
    assert apps.dns_probe(DOMAIN, '136.116.89.163')['route'] == 'OTHER_OR_PROXY'

def test_dns_timeout_is_unknown(monkeypatch):
    monkeypatch.setattr(apps, 'command', lambda *a: None)
    assert apps.dns_probe(DOMAIN, '136.116.89.163')['route'] == 'UNKNOWN'

def test_json_output(local, monkeypatch, capsys):
    monkeypatch.setattr(apps, 'ROOTS', {'production': local})
    assert apps.main(['list','-o','json']) == 0
    assert json.loads(capsys.readouterr().out)['applications'][0]['domain'] == DOMAIN

def test_teardown_patterns():
    for name in ('autokom-ha-web-mzx4','autokom-ha-web-tg19','autokom-ha-web-wx10'):
        assert teardown.WORKER_RE.fullmatch(name)
    assert not teardown.WORKER_RE.fullmatch(teardown.PRIMARY)
    assert not teardown.WORKER_RE.fullmatch('autokom-ha-web-mzx4/extra')
    assert teardown.DOMAIN_RE.fullmatch(DOMAIN)
    assert teardown.TEMPLATE_RE.fullmatch('autokom-ha-tpl-1234')
    for pattern,prefix in ((teardown.APP_BACKEND_RE,'b'),(teardown.APP_HEALTH_RE,'h'),(teardown.APP_NEG_RE,'n')):
        assert pattern.fullmatch('ak-'+prefix+'-'+'a'*12+'-'+'b'*12)


def test_docker_inventory_uses_only_selected_fields(monkeypatch):
    def command(args, timeout=8):
        if args[1] == 'ps': return NAME + '\nmysql\n'
        assert '.Config.Env' not in ' '.join(args)
        assert args[-1] == NAME
        return '"running"\t"healthy"\t{"network":{"IPAddress":"172.26.0.2"}}\n'
    monkeypatch.setattr(apps, 'command', command)
    assert apps.docker_inventory() == {NAME:{'status':'running','health':'healthy','docker_ips':['172.26.0.2']}}


def test_teardown_dependency_order():
    text = (ROOT / 'scripts/ha/autokom_ha_teardown.py').read_text()
    assert text.index("_delete_if_exists(doc['backends']") < text.index("'managed', 'delete', MIG") < text.index("_delete_if_exists(doc['health_checks']")
