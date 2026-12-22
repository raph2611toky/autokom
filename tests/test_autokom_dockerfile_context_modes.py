"""Regression for restrictive Jenkins source modes copied into UID 10001 images."""
import os
import stat
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, skipUnless
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'scripts/runtime'))
import autokom_agent_local as agent


def mode(path):
    return stat.S_IMODE(path.lstat().st_mode)


class DockerfileContextModes(TestCase):
    def test_private_context_canonicalizes_source_only(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            source = root/'checkout'; source.mkdir(mode=0o700)
            (source/'assets').mkdir(mode=0o700)
            (source/'Dockerfile').write_text('FROM python:3.12-slim\nCOPY . .\n')
            (source/'index.html').write_text('Atelier')
            (source/'assets'/'style.css').write_text('body {}')
            (source/'entrypoint.sh').write_text('#!/bin/sh\n')
            (source/'.dockerignore').write_text('.git\n')
            (source/agent.SOURCE_MARKER).write_text('{}')
            (source/'.git').mkdir(mode=0o700)
            (source/'.git'/'config').write_text('metadata')
            (source/'.env').write_text('fixture')
            (source/'.ssh').mkdir(mode=0o700)
            (source/'.ssh'/'test.key').write_text('fixture')
            (source/'.env').chmod(0o600)
            (source/'.ssh'/'test.key').chmod(0o600)
            for item in (source/'Dockerfile',source/'index.html',source/'assets'/'style.css',source/'.dockerignore',source/agent.SOURCE_MARKER,source/'.git'/'config'):
                item.chmod(0o600)
            (source/'entrypoint.sh').chmod(0o700)
            outside = root/'outside'; outside.write_text('private'); outside.chmod(0o600)
            (source/'link').symlink_to(outside)
            (source/'assets-link').symlink_to(source/'assets', target_is_directory=True)
            private = root/'stage'; private.mkdir(mode=0o700)
            target = private/'context'
            self.assertGreater(agent.prepare_dockerfile_build_context(source,target),0)
            self.assertEqual(mode(private),0o700)
            self.assertEqual(mode(target),0o755)
            self.assertEqual(mode(target/'assets'),0o755)
            self.assertEqual(mode(target/'index.html'),0o644)
            self.assertEqual(mode(target/'assets'/'style.css'),0o644)
            self.assertEqual(mode(target/'entrypoint.sh'),0o755)
            self.assertEqual(mode(target/agent.SOURCE_MARKER),0o600)
            self.assertEqual(mode(target/'.git'),0o700)
            self.assertEqual(mode(target/'.git'/'config'),0o600)
            self.assertEqual(mode(target/'.env'),0o600)
            self.assertEqual(mode(target/'.ssh'),0o700)
            self.assertEqual(mode(target/'.ssh'/'test.key'),0o600)
            self.assertTrue((target/'link').is_symlink())
            self.assertTrue((target/'assets-link').is_symlink())
            self.assertEqual(mode(outside),0o600)
            self.assertEqual(mode(source),0o700)
            self.assertEqual(mode(source/'index.html'),0o600)
            self.assertEqual((target/'Dockerfile').read_bytes(),(source/'Dockerfile').read_bytes())
            self.assertEqual((target/'.dockerignore').read_bytes(),(source/'.dockerignore').read_bytes())

    def test_failed_build_removes_staged_context_and_artifact(self):
        with TemporaryDirectory() as directory:
            root=Path(directory); ws=root/'repo'; ws.mkdir(); (ws/'.git').mkdir()
            nested=ws/'docker'; nested.mkdir(); (nested/'Dockerfile').write_text('FROM scratch\n')
            artifacts=root/'artifacts'; artifacts.mkdir()
            doc={'run_id':'11111111-1111-4111-8111-111111111111','build':{'root':'','method':'DOCKERFILE','runtime':'OTHER','dockerfile':'docker/Dockerfile','port':8000,'build_command':'','start_command':''}}
            seen=[]
            def execute(args, **kwargs):
                ctx=Path(next(v.split('=',1)[1] for v in args if v.startswith('context=')))
                self.assertIn('dockerfile='+str(ctx/'docker'),args)
                self.assertEqual((ctx/'docker'/'Dockerfile').read_text(),'FROM scratch\n')
                seen.append(ctx.parent)
                raise SystemExit(2)
            with patch.dict(os.environ,{'WORKSPACE':str(ws),'AUTOKOM_ARTIFACT_DIR':str(artifacts)}),patch.object(agent,'buildkit_preflight'),patch.object(agent,'execute',side_effect=execute):
                with self.assertRaises(SystemExit): agent.build(doc)
            self.assertEqual(len(seen),1)
            self.assertFalse(seen[0].exists())
            self.assertFalse(list(artifacts.iterdir()))

    @skipUnless(os.geteuid() == 0 and shutil.which('git'), 'Requires root for a local UID 10001 regression, not Docker')
    def test_real_git_umask_and_python_http_handler_as_unprivileged_uid(self):
        # Public traversal of the outer fixture represents the copied image, NOT
        # the real staging directory (its enclosing directory remains 0700).
        with TemporaryDirectory() as directory:
            root=Path(directory); root.chmod(0o755)
            repo=root/'origin'; repo.mkdir()
            (repo/'index.html').write_text('Atelier')
            subprocess.run(['git','init','-q',str(repo)],check=True)
            subprocess.run(['git','-C',str(repo),'add','.'],check=True)
            subprocess.run(['git','-C',str(repo),'-c','user.name=Fixture','-c','user.email=test@example.invalid','commit','-qm','fixture'],check=True)
            source=root/'checkout'
            subprocess.run(['git','clone','-q',str(repo),str(source)],check=True,umask=0o077)
            self.assertEqual(mode(source/'index.html'),0o600)
            stage=root/'stage'; stage.mkdir(mode=0o700)
            target=stage/'context'; agent.prepare_dockerfile_build_context(source,target)
            image=root/'image'; shutil.copytree(target,image,symlinks=True)
            program = """from http.server import SimpleHTTPRequestHandler
import sys
class Handler(SimpleHTTPRequestHandler):
 def send_error(self,code,*args): print(code)
 def send_response(self,code,*args): print(code)
 def send_header(self,*args): pass
 def end_headers(self): pass
h=object.__new__(Handler); h.directory=sys.argv[1]; h.path='/'; h.headers={}; f=h.send_head(); f.close() if f else None
"""
            for tree, expected in ((source,'404'),(image,'200')):
                proc=subprocess.run([sys.executable,'-c',program,str(tree)],user=10001,group=10001,extra_groups=[],capture_output=True,text=True,check=True)
                self.assertEqual(proc.stdout.strip(),expected)
            self.assertEqual(mode(stage),0o700)
