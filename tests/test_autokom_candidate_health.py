"""Candidate HTTP contract: local HTTP servers and simulated Docker/Nginx only."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer, SimpleHTTPRequestHandler
from pathlib import Path
from functools import partial
from unittest import TestCase
from unittest.mock import patch, Mock, mock_open
import json
import socket
import sys
import tempfile
import threading

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts/lib'))
import autokom_platform_broker as broker
import autokom_internal_ingress as ingress
import autokom_customer_diagnostics as diagnostics

NAME = 'autokom-' + 'a' * 20
NET = 'autokom-' + 'b' * 20
ENV = 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb'
RID = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'
PRIVATE = '172.30.22.5'


def relay():
    return {'port': 31000, 'container_ip': PRIVATE, 'internal_port': 8000, 'ingress_mode': ingress.MODE}


def response(status, transport='http'):
    return {'http': status, 'transport': transport}


class Clock:
    def __init__(self): self.now = 0
    def monotonic(self): return self.now
    def sleep(self, seconds): self.now += seconds


class CandidateHTTP(TestCase):
    def start_server(self, handler):
        server = ThreadingHTTPServer(('127.0.0.1', 0), handler)
        thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.shutdown)
        return server.server_port

    def test_real_python_static_http_server_like_atelier(self):
        with tempfile.TemporaryDirectory() as directory:
            Path(directory, 'index.html').write_text('<html>Atelier</html>')
            port = self.start_server(partial(SimpleHTTPRequestHandler, directory=directory))
            self.assertEqual(ingress.probe_application('127.0.0.1', port, '/'), response(200))
            self.assertEqual(ingress.probe_application('127.0.0.1', port, '/missing'), response(404))

    def test_http_redirect_is_not_followed_and_error_status_is_preserved(self):
        paths = []
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                paths.append(self.path)
                self.send_response(302 if self.path == '/redirect' else 503)
                self.send_header('Location', '/must-not-follow')
                self.end_headers()
            def log_message(self, *args): pass
        port = self.start_server(Handler)
        self.assertEqual(ingress.probe_application('127.0.0.1', port, '/redirect'), response(302))
        self.assertEqual(paths, ['/redirect'])
        self.assertEqual(ingress.probe_application('127.0.0.1', port, '/error'), response(503))

    def test_refused_and_timeout_distinguished(self):
        for exc, label in ((ConnectionRefusedError(), 'refused'), (TimeoutError(), 'timeout'), (OSError(), 'network_error')):
            with self.subTest(label=label), patch.object(ingress.http.client, 'HTTPConnection') as connection:
                connection.return_value.request.side_effect = exc
                self.assertEqual(ingress.probe_application('127.0.0.1', 8000, '/'), response(0, label))
                connection.return_value.close.assert_called_once()

    def test_invalid_destinations_and_reserved_probe_path_never_contact_network(self):
        with patch.object(ingress.http.client, 'HTTPConnection') as connection:
            for address, path in (('8.8.8.8', '/'), ('169.254.169.254', '/'), ('127.0.0.1', '//example.com'),
                                  ('127.0.0.1', '/__autokom_ingress_probe_' + 'a'*20),
                                  ('127.0.0.1', '/a\r\n'), ('127.0.0.1', '/x%20')):
                self.assertEqual(ingress.probe_application(address, 8000, path), response(0, 'invalid_endpoint'))
            connection.assert_not_called()

    def test_port_verification_only_returns_fixed_marker(self):
        for output, expected in (('yes\n', True), ('\n', False), ('yesyes\n', False)):
            with patch.object(broker, 'run', return_value=output) as command:
                self.assertEqual(broker._dockerfile_port_confirmed(NAME, 8000), expected)
                args = command.call_args.args[0]
                self.assertEqual(args[:4], ['docker', 'container', 'inspect', NAME])
                self.assertIn('eq . "PORT=8000"', args[-1])
                self.assertEqual(command.call_args.kwargs['max_output'], 64)


class CandidateGate(TestCase):
    def evaluate(self, probes, markers=True, reconcile=False, duration=7):
        data = relay()
        with patch.object(broker, 'time', Clock()), \
             patch.object(ingress, 'probe_application', side_effect=probes) as probe, \
             patch.object(ingress, 'probe_relay', return_value=markers), \
             patch.object(ingress, 'container_ipv4', return_value=PRIVATE), \
             patch.object(ingress, 'reconcile', return_value=reconcile) as repair, \
             patch.object(broker, 'run'):
            result = broker._candidate_health(NAME, NET, 8000, '/', data, timeout=duration)
            return result, probe, repair

    def test_valid_200_and_redirect_with_verified_relay(self):
        for status in (200, 301, 302):
            result, probe, repair = self.evaluate([response(status)])
            self.assertTrue(result['ready'])
            probe.assert_called_once_with('127.0.0.1', 31000, '/')
            repair.assert_not_called()

    def test_one_reconcile_then_healthy_relay(self):
        data = relay()
        def repair(candidate, **kwargs):
            candidate['container_ip'] = '172.30.22.6'
            return True
        with patch.object(broker, 'time', Clock()), \
             patch.object(ingress, 'probe_application', side_effect=[response(502)]*3+[response(200)]), \
             patch.object(ingress, 'probe_relay', return_value=True), \
             patch.object(ingress, 'reconcile', side_effect=repair) as fix:
            result = broker._candidate_health(NAME, NET, 8000, '/', data)
        self.assertTrue(result['ready'])
        self.assertTrue(result['relay_reconciled'])
        self.assertEqual(data['container_ip'], '172.30.22.6')
        fix.assert_called_once()

    def test_confirmed_direct_health_can_trigger_one_validated_reload(self):
        with patch.object(broker, 'time', Clock()), \
             patch.object(ingress, 'probe_application', side_effect=[response(502)]*3+[response(200),response(200)]), \
             patch.object(ingress, 'probe_relay', return_value=True), \
             patch.object(ingress, 'reconcile', return_value=False) as repair, \
             patch.object(broker, 'run') as execute:
            result = broker._candidate_health(NAME, NET, 8000, '/', relay())
        self.assertTrue(result['ready'])
        self.assertTrue(result['relay_reloaded'])
        repair.assert_called_once()
        self.assertEqual([call.args[0] for call in execute.call_args_list],
                         [['nginx','-t'], ['systemctl','reload','nginx']])

    def test_private_success_cannot_bypass_bad_relay(self):
        for marker, reason in ((True, 'healthcheck_relay_upstream'), (False, 'healthcheck_relay_unavailable')):
            result, probe, repair = self.evaluate([response(502)]*3+[response(200),response(502),response(200)], markers=marker)
            self.assertFalse(result['ready'])
            self.assertEqual(result['reason'], reason)
            self.assertEqual(result['upstream_http'], 200)
            self.assertEqual(result['relay_http'], 502)
            self.assertEqual(probe.call_args.args, (PRIVATE, 8000, '/'))
            repair.assert_called_once()

    def test_http_404_is_not_no_http_and_never_approved(self):
        result, _, repair = self.evaluate([response(404)]*5)
        self.assertFalse(result['ready'])
        self.assertEqual(result['reason'], 'healthcheck_http_status')
        self.assertEqual(result['upstream_http'], 404)
        repair.assert_not_called()

    def test_unreachable_app_does_not_change_port(self):
        result, probe, repair = self.evaluate([response(502)]*3+[response(0, 'refused'),response(502),response(0, 'refused')])
        self.assertFalse(result['ready'])
        self.assertEqual(result['reason'], 'healthcheck_upstream_unreachable')
        self.assertEqual(result['upstream_transport'], 'refused')
        self.assertEqual(probe.call_args.args[1], 8000)
        repair.assert_called_once()

    def test_transient_network_attach_does_not_cut_startup_window_short(self):
        with patch.object(broker, 'time', Clock()), \
             patch.object(ingress, 'probe_application', side_effect=[response(502)]*3+[response(200)]), \
             patch.object(ingress, 'probe_relay', return_value=True), \
             patch.object(ingress, 'reconcile', side_effect=ingress.IngressError(
                 'AUTOKOM_CONTAINER_NETWORK_INVALID', 'pending', reason='ipv4_pending')):
            self.assertTrue(broker._candidate_health(NAME, NET, 8000, '/', relay())['ready'])

    def test_tampered_relay_fails_closed(self):
        with patch.object(broker, 'time', Clock()), \
             patch.object(ingress, 'probe_application', return_value=response(502)), \
             patch.object(ingress, 'reconcile', side_effect=ingress.IngressError('AUTOKOM_INGRESS_FILE_TAMPERED', 'invalid')):
            with self.assertRaises(ingress.IngressError):
                broker._candidate_health(NAME, NET, 8000, '/', relay())


class SafeDiagnostic(TestCase):
    def test_no_sensitive_values_or_host_port_in_health_metadata(self):
        result = diagnostics._safe_health({'expected_port':8000, 'port_injected':True, 'relay_http':502,
            'upstream_http':0, 'upstream_transport':'refused', 'relay_transport':'secret=unsafe',
            'relay_reconciled':False, 'upstream_address':PRIVATE, 'raw':'secret', 'host_port':31000})
        self.assertEqual(result, {'expected_port':8000, 'port_injected':True, 'relay_http':502,
            'upstream_http':0, 'upstream_transport':'refused', 'relay_reconciled':False})

    def test_listener_reports_only_expected_port_and_handles_unreadable_proc(self):
        tables = 'sl local_address rem_address st\n 0: 00000000:1F40 00000000:0000 0A\n'
        with patch.object(diagnostics, '_read_docker', return_value='1234'), \
             patch.object(diagnostics.Path, 'open', mock_open(read_data=tables)):
            self.assertEqual(diagnostics._listener_status(NAME, 8000), 'present')
            self.assertEqual(diagnostics._listener_status(NAME, 8080), 'absent')
        with patch.object(diagnostics, '_read_docker', return_value='1234'), \
             patch.object(diagnostics.Path, 'open', side_effect=PermissionError()):
            self.assertEqual(diagnostics._listener_status(NAME, 8000), 'unknown')

    def test_metadata_survives_capture_and_scoped_read(self):
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(diagnostics, '_read_docker', side_effect=[json.dumps({'Status':'running','ExitCode':0}), '']), \
             patch.object(diagnostics, '_listener_status', return_value='present'):
            result = diagnostics.capture(directory, ENV, RID, NAME, reason='healthcheck_upstream_unreachable',
                health={'expected_port':8000,'port_injected':True,'upstream_http':0,'upstream_transport':'refused'})
            self.assertEqual(result['health']['listener'], 'present')
            self.assertEqual(diagnostics.read(directory, ENV, RID)['health'], result['health'])
            self.assertFalse(diagnostics.read(directory, RID, RID)['available'])


class RuntimeTransaction(TestCase):
    def run_candidate(self, *, healthy, port_confirmed=True):
        from contextlib import ExitStack
        from types import SimpleNamespace
        params = {'environment_id':ENV, 'run_id':RID, 'cpu_millicores':500, 'memory_mb':256,
                  'storage_mb':256, 'internal_port':8000, 'replicas':1, 'healthcheck':'/',
                  'variables':{}, 'dockerfile_port':True}
        with tempfile.TemporaryDirectory() as directory, ExitStack() as ctx:
            root = Path(directory); state = root/'state'; images = root/'images'
            (state/ENV).mkdir(parents=True); images.mkdir()
            (images/(RID+'.tar')).write_bytes(b'x'*2048)
            prior = {'environment_id':ENV, 'run_id':'cccccccc-cccc-4ccc-8ccc-cccccccccccc',
                     'name':'autokom-'+'c'*20, 'port':32000}
            current = state/ENV/'current.json'; current.write_text(json.dumps(prior))
            for key, value in (('STATE',state),('IMAGES',images),('PREPROD',False)):
                ctx.enter_context(patch.object(broker,key,value))
            ctx.enter_context(patch.object(ingress,'preflight'))
            ctx.enter_context(patch.object(broker.preview,'policy',return_value=False))
            ctx.enter_context(patch.object(broker,'ha_feature_enabled',return_value=False))
            ctx.enter_context(patch.object(broker.shutil,'disk_usage',return_value=SimpleNamespace(free=2**32)))
            sysrun=ctx.enter_context(patch.object(broker.subprocess,'run',return_value=SimpleNamespace(returncode=1)))
            def execute(argv, **kwargs):
                if argv[:3]==['docker','image','inspect']: return 'sha256:'+'a'*64
                if argv[:3]==['docker','container','inspect']: return 'yes' if port_confirmed else ''
                return ''
            commands=ctx.enter_context(patch.object(broker,'run',side_effect=execute))
            make=ctx.enter_context(patch.object(ingress,'create',return_value=relay()))
            remove=ctx.enter_context(patch.object(ingress,'remove'))
            health=ctx.enter_context(patch.object(broker,'_candidate_health',return_value={'ready':healthy,
                'reason':'healthcheck_upstream_unreachable','relay_http':502,'upstream_http':0}))
            events=[]
            def capture(*args,**kwargs): events.append('diagnostic'); self.assertTrue(current.exists())
            diagnostic=ctx.enter_context(patch.object(broker,'capture_customer_diagnostics',side_effect=capture))
            def subprocess_call(argv,**kwargs):
                if argv[:3]==['docker','rm','-f']: events.append('remove')
                return SimpleNamespace(returncode=1)
            sysrun.side_effect=subprocess_call
            if healthy and port_confirmed:
                result=broker._docker_deploy_inner(params)
                self.assertEqual(result['container'],'autokom-'+RID.replace('-', '')[:20])
                self.assertEqual(json.loads(current.read_text())['run_id'],RID)
                self.assertEqual(json.loads((state/ENV/'previous.json').read_text()),prior)
                diagnostic.assert_not_called(); remove.assert_not_called()
            else:
                code='AUTOKOM_CONTAINER_HEALTHCHECK_FAILED' if port_confirmed else 'AUTOKOM_CONTAINER_PORT_INJECTION_FAILED'
                with self.assertRaisesRegex(broker.BrokerError,code): broker._docker_deploy_inner(params)
                self.assertEqual(json.loads(current.read_text()),prior)
                self.assertFalse((state/ENV/'previous.json').exists())
                self.assertEqual(events,['diagnostic','remove'])
                diagnostic.assert_called_once()
                if port_confirmed: remove.assert_called_once()
                else: make.assert_not_called(); health.assert_not_called()
            argv=next(call.args[0] for call in commands.call_args_list if call.args[0][:3]==['docker','run','-d'])
            for flag in ('--read-only','--cap-drop','--security-opt','--user','--memory','--pids-limit','PORT=8000'):
                self.assertIn(flag,argv)
            self.assertNotIn('--publish',argv)
            self.assertNotIn('--privileged',argv)
            self.assertFalse((state/ENV/(RID+'.env')).exists())

    def test_healthy_candidate_preserves_previous_for_commit(self): self.run_candidate(healthy=True)
    def test_failed_candidate_keeps_previous_and_captures_before_removal(self): self.run_candidate(healthy=False)
    def test_missing_port_injection_stops_before_nginx_or_health(self): self.run_candidate(healthy=False,port_confirmed=False)
