"""Regression tests without Docker, production files, or the Django database."""
import ast
import sys
from pathlib import Path
from unittest import TestCase
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts/lib'))
import autokom_platform_broker as broker

class DockerfilePortTests(TestCase):
    def test_port_is_injected_only_for_dockerfile(self):
        self.assertEqual(broker._dockerfile_port_args({'dockerfile_port': True}, 8000), ['--env', 'PORT=8000'])
        self.assertEqual(broker._dockerfile_port_args({}, 8080), [])
        self.assertEqual(broker._dockerfile_port_args({'dockerfile_port': 'true'}, 8080), [])

    def test_both_runtime_paths_use_port_and_keep_isolation(self):
        source = Path(broker.__file__).read_text()
        for name in ('_dynamic_preview', '_docker_deploy_inner'):
            node = next(n for n in ast.parse(source).body if isinstance(n, ast.FunctionDef) and n.name == name)
            body = ast.get_source_segment(source, node)
            self.assertIn('_dockerfile_port_args(params, port)', body)
            for flag in ('--read-only', '--cap-drop', '--user', '10001:10001', '--memory'):
                self.assertIn(flag, body)

    def test_atelier_style_source_uses_original_dockerfile(self):
        import os
        import tempfile
        from unittest.mock import patch
        sys.path.insert(0, str(ROOT / 'scripts/runtime'))
        import autokom_agent_local as agent
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / 'repo'; ws.mkdir(); (ws / '.git').mkdir()
            (ws / 'index.html').write_text('<html>Atelier</html>')
            recipe = 'FROM python:3.12-slim\nWORKDIR /app\nCOPY . .\nRUN pip install flask\nCMD python3 -m http.server $PORT\n'
            (ws / 'Dockerfile').write_text(recipe)
            artifacts = root / 'artifacts'; artifacts.mkdir()
            doc = {'run_id': '11111111-1111-4111-8111-111111111111', 'build': {
                'root': '', 'method': 'DOCKERFILE', 'runtime': 'OTHER', 'dockerfile': 'Dockerfile',
                'port': 8000, 'build_command': '', 'start_command': '', 'output_directory': ''}}
            def execute(argv, timeout=0):
                self.assertEqual(argv[0], 'buildctl')
                recipe_dir = Path(next(x.split('=',1)[1] for x in argv if x.startswith('dockerfile=')))
                self.assertNotEqual(recipe_dir, ws)
                self.assertEqual(recipe_dir.parent.stat().st_mode & 0o777, 0o700)
                self.assertEqual((recipe_dir / "index.html").stat().st_mode & 0o777, 0o644)
                self.assertEqual((recipe_dir/'Dockerfile').read_text(), recipe)
                self.assertFalse(any('build-arg:' in arg for arg in argv))
                Path(next(x.split('dest=',1)[1] for x in argv if 'dest=' in x)).write_bytes(b'0'*2048)
            with patch.dict(os.environ, {'WORKSPACE': str(ws), 'AUTOKOM_ARTIFACT_DIR': str(artifacts)}), \
                 patch.object(agent, 'buildkit_preflight'), patch.object(agent, 'execute', side_effect=execute) as build:
                agent.build(doc)
                build.assert_called_once()
            self.assertTrue((artifacts / (doc['run_id']+'.tar')).is_file())
