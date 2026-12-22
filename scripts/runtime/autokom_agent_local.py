#!/usr/bin/env python3
"""Trusted Jenkins agent: fetch signed manifest, scan sources, export a local image.

Run on isolated builder WITHOUT Docker socket, root or Nginx access. Never use shell.
The build artifact is consumed by the privileged AUTOKOM broker only after success.
"""
import hashlib
import hmac
import json
import io
import zipfile
import os
from pathlib import Path
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit
from urllib.error import HTTPError, URLError
from urllib.request import Request,build_opener,HTTPRedirectHandler
# The runner is loaded both as a Jenkins script and through importlib in tests.
_RUNTIME_DIR = str(Path(__file__).resolve().parent)
if _RUNTIME_DIR not in sys.path:
    sys.path.insert(0, _RUNTIME_DIR)
from autokom_backend_recipes import (BACKEND_PROFILES, BACKEND_RUNTIME, backend_recipe, validate_backend_source)
from autokom_npm_install import install_step
# The policy is pure Python and shared with Django; never import a client module.
_BACKEND_PY = Path(__file__).resolve().parents[2] / "platform" / "backend"
if not (_BACKEND_PY / "apps" / "projects" / "git" / "sqlite_policy.py").is_file():
    raise RuntimeError("AUTOKOM SQLite policy missing: backend source deployment incomplete")
if str(_BACKEND_PY) not in sys.path:
    sys.path.insert(0, str(_BACKEND_PY))
from apps.projects.git.sqlite_policy import sqlite_storage_warning
from autokom_frontend_recipes import (ALL_PROFILES, STATIC_PROFILES, recipe as frontend_recipe,
    static_server_config, validate_profile_source)

UUID=re.compile(r'^[a-f0-9-]{36}$')
SHA=re.compile(r'^[a-f0-9]{40}$')
REPO=re.compile(r'^[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+$')


def fail(msg):
    print('AUTOKOM_LOG: '+msg,flush=True)
    raise SystemExit(2)


def stage(name,state):print(f'AUTOKOM_STAGE:{name}:{state}',flush=True)

class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):return None


def manifest():
    rid=os.getenv('AUTOKOM_RUN_ID','')
    key=os.getenv('AUTOKOM_RUNNER_SHARED_KEY','')
    base=os.getenv('AUTOKOM_API_BASE','').rstrip('/')
    parsed=urlsplit(base)
    if not UUID.fullmatch(rid) or not len(key)>=32 or parsed.scheme!='https' or not parsed.hostname or parsed.path not in ('','/'):
        fail('Configuration du runner manquante ou non sécurisée.')
    timestamp=str(int(time.time()))
    signature=hmac.new(key.encode(),f'autokom-runner:v1:{timestamp}:{rid}'.encode(),hashlib.sha256).hexdigest()
    req=Request(base+f'/api/internal/runner/deployments/{rid}/manifest/',headers={
        'X-Autokom-Runner-Time':timestamp,'X-Autokom-Runner-Signature':signature})
    try:
        with build_opener(NoRedirect()).open(req,timeout=15) as response:
            doc=json.loads(response.read(125000))
    except Exception:
        fail('Manifeste non disponible; vérifier les secrets du runner.')
    if (doc.get('run_id')!=rid or not SHA.fullmatch(doc.get('commit_sha',''))
            or not REPO.fullmatch(doc.get('repository',''))
            or doc.get('mode') not in ('DEVOPS','DEVSECOPS')):
        fail('Manifeste invalide ou mode de pipeline non reconnu.')
    return doc


def buildkit_preflight():
    """Fail closed with an actionable, non-secret reason before building.

    A client must never be given access to the host Docker socket or rootful
    BuildKit socket. The isolated agent needs its own UNIX BuildKit endpoint.
    """
    if not shutil.which('buildctl'):
        fail('Compilation indisponible : client BuildKit absent sur le serveur.')
    endpoint = os.getenv('BUILDKIT_HOST', '').strip()
    if not endpoint.startswith('unix:///') or '?' in endpoint or '#' in endpoint:
        fail('Compilation indisponible : socket BuildKit isolé non configuré.')
    address = endpoint[len('unix://'):]
    if not address.startswith('/') or '\x00' in address:
        fail('Compilation indisponible : adresse BuildKit locale invalide.')
    path = Path(address)
    # Never permit the privileged daemon's default socket as a fallback.
    allowed = Path('/run/autokom-buildkit/buildkitd.sock')
    if path != allowed:
        fail('Compilation indisponible : socket BuildKit non isolé.')
    try:
        if path.is_symlink() or not stat.S_ISSOCK(path.stat().st_mode):
            fail('Compilation indisponible : socket BuildKit invalide.')
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(3)
            connection.connect(address)
    except FileNotFoundError:
        fail('Compilation indisponible : socket BuildKit absent, service à provisionner.')
    except (PermissionError, ConnectionRefusedError, TimeoutError, OSError):
        fail('Compilation indisponible : service BuildKit isolé inaccessible.')


def execute(argv,timeout=1500):
    env={k:v for k,v in os.environ.items() if k not in ('AUTOKOM_RUNNER_SHARED_KEY',
         'JENKINS_API_TOKEN','GITHUB_TOKEN','GITHUB_APP_CLIENT_SECRET','AWS_SECRET_ACCESS_KEY','AWS_SESSION_TOKEN')}
    if argv and argv[0] == 'trivy':
        # Keep Jenkins scans out of root's shared cache and Django's private tree.
        env['TRIVY_CACHE_DIR'] = '/var/lib/autokom-jenkins-agent-v2/.cache/trivy'
        env['XDG_CACHE_HOME'] = '/var/lib/autokom-jenkins-agent-v2/.cache'
        # Do not load configuration from the current working directory.
        # Jenkins sources can contain untrusted trivy.yaml, .trivyignore and
        # trivy-secret.yaml files. They must not override security policy.
        # Explicit empty CLI flags are required: empty env vars are ignored.
        if len(argv) > 1 and argv[1] in ('fs', 'filesystem'):
            argv = [*argv[:2], '--config=', '--ignorefile=',
                    '--secret-config=', *argv[2:]]
        else:
            argv = [argv[0], '--config=', *argv[1:]]
    try:
        subprocess.run(argv,check=True,timeout=timeout,env=env)
    except FileNotFoundError:
        fail('Commande approuvée indisponible sur le serveur.')
    except PermissionError:
        fail('Exécution refusée par les permissions de l’agent isolé.')
    except subprocess.TimeoutExpired:
        fail('Étape de compilation expirée; vérifier les journaux administrateur.')
    except subprocess.CalledProcessError as exc:
        # Raw build output remains in Jenkins, not exposed through the client API.
        if argv and argv[0] == 'buildctl':
            fail('Compilation échouée (BuildKit, code retour %d). Vérifier le journal administrateur.' % exc.returncode)
        fail('Analyse refusée (code retour %d). Vérifier le journal administrateur.' % exc.returncode)
    except OSError:
        fail('Commande du runner indisponible; vérifier le serveur.')


SOURCE_ARCHIVE_LIMIT = 128 * 1024 * 1024
SOURCE_EXPANDED_LIMIT = 512 * 1024 * 1024
SOURCE_FILE_LIMIT = 128 * 1024 * 1024
SOURCE_MEMBER_LIMIT = 20000
SOURCE_MARKER = '.autokom-source.json'


def _runner_headers(doc):
    rid = doc.get('run_id', '')
    key = os.getenv('AUTOKOM_RUNNER_SHARED_KEY', '')
    if not UUID.fullmatch(rid) or len(key) < 32:
        fail('Authentification du runner GitHub indisponible.')
    epoch = str(int(time.time()))
    sig = hmac.new(key.encode(), f'autokom-runner:v1:{epoch}:{rid}'.encode(), hashlib.sha256).hexdigest()
    return {'X-Autokom-Runner-Time': epoch, 'X-Autokom-Runner-Signature': sig}


def _archive_parts(archive):
    """Validate all paths/attributes BEFORE extracting untrusted GitHub bytes."""
    names = set()
    parts = []
    root = None
    total = 0
    for info in archive.infolist():
        raw = info.filename
        if len(parts) >= SOURCE_MEMBER_LIMIT or not raw or len(raw) > 800:
            fail('Archive GitHub trop volumineuse ou chemin invalide.')
        if raw.startswith('/') or '\\' in raw or '\x00' in raw or '//' in raw:
            fail('Chemin GitHub non sécurisé.')
        segments = raw.rstrip('/').split('/')
        if not segments or any(part in ('', '.', '..') for part in segments):
            fail('Archive GitHub contient une traversée de chemin.')
        if root is None:
            root = segments[0]
        if segments[0] != root:
            fail('Structure d’archive GitHub invalide.')
        # GitHub zipballs normally start with one top-level directory entry.
        if len(segments) == 1 and info.is_dir():
            continue
        if len(segments) < 2 or segments[-1] == SOURCE_MARKER:
            # The source marker is generated by AUTOKOM and must not come from git.
            fail('Structure d’archive GitHub invalide.')
        if any(part == '.git' for part in segments):
            fail('Archive GitHub avec métadonnées Git non autorisées.')
        rel = '/'.join(segments[1:])
        if rel in names:
            fail('Fichier dupliqué dans l’archive GitHub.')
        names.add(rel)
        mode = info.external_attr >> 16
        if stat.S_ISLNK(mode) or (stat.S_IFMT(mode) not in (0, stat.S_IFREG, stat.S_IFDIR)):
            fail('Archive GitHub contenant un lien ou fichier spécial.')
        if info.file_size > SOURCE_FILE_LIMIT:
            fail('Fichier source trop volumineux.')
        total += info.file_size
        if total > SOURCE_EXPANDED_LIMIT:
            fail('Sources GitHub trop volumineuses.')
        parts.append((info, segments[1:]))
    if not parts:
        fail('Archive GitHub vide.')
    return parts


def _unpack_private_source(data, workspace, doc):
    """Extract a pinned snapshot without executing customer code or trusting symlinks."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            checked = _archive_parts(archive)
            for info, segments in checked:
                target = workspace.joinpath(*segments)
                if info.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                count = 0
                with archive.open(info) as src, target.open('xb') as dest:
                    while True:
                        chunk = src.read(1024 * 1024)
                        if not chunk:
                            break
                        count += len(chunk)
                        if count > SOURCE_FILE_LIMIT:
                            fail('Archive GitHub : dépassement de la taille déclarée.')
                        dest.write(chunk)
                os.chmod(target, 0o755 if (info.external_attr >> 16) & 0o111 else 0o644)
    except (OSError, ValueError, zipfile.BadZipFile, EOFError):
        fail('Archive GitHub invalide ou inaccessible.')
    marker = workspace / SOURCE_MARKER
    marker.write_text(json.dumps({'run_id': doc['run_id'], 'commit_sha': doc['commit_sha']}), encoding='utf-8')
    os.chmod(marker, 0o600)


def private_source(doc):
    """Fetch a single commit via Django; no GitHub OAuth credential on Jenkins."""
    workspace_raw = os.getenv('WORKSPACE', '')
    if not workspace_raw:
        fail('Espace Jenkins absent.')
    workspace = Path(workspace_raw)
    if workspace.is_symlink() or not workspace.is_dir():
        fail('Espace Jenkins non conforme.')
    if any(workspace.iterdir()):
        fail('Espace Jenkins non vide : nettoyage isolé requis.')
    base = os.getenv('AUTOKOM_API_BASE', '').rstrip('/')
    uri = urlsplit(base)
    if (uri.scheme != 'https' or not uri.hostname or uri.username or uri.password
            or uri.path not in ('', '/') or uri.query or uri.fragment):
        fail('URL du backend AUTOKOM non conforme.')
    url = base + f"/api/internal/runner/deployments/{doc['run_id']}/source/"
    req = Request(url, headers=_runner_headers(doc))
    try:
        with build_opener(NoRedirect()).open(req, timeout=150) as response:
            if response.status != 200 or response.headers.get_content_type() != 'application/zip':
                fail('Dépôt GitHub privé non autorisé. Vérifier la connexion GitHub App et Contents: read.')
            with tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024) as data:
                count = 0
                while True:
                    block = response.read(1024 * 1024)
                    if not block:
                        break
                    count += len(block)
                    if count > SOURCE_ARCHIVE_LIMIT:
                        fail('Archive GitHub dépassant la limite autorisée.')
                    data.write(block)
                data.seek(0)
                _unpack_private_source(data.read(), workspace, doc)
    except HTTPError as exc:
        if exc.code in (401, 403, 404):
            fail('GitHub App : dépôt privé non autorisé. Reconnecter le compte ou autoriser Contents: read.')
        fail('Service de récupération GitHub indisponible (HTTP %d).' % exc.code)
    except (URLError, OSError, TimeoutError, ValueError):
        fail('Téléchargement GitHub privé indisponible, vérifier l’autorisation du dépôt.')
    print('AUTOKOM_TECH:Commit privé récupéré via GitHub App, sans credential Jenkins permanent.', flush=True)


def source(doc):
    workspace=Path(os.getenv('WORKSPACE','')).resolve()
    if not workspace.is_dir():fail('Source GitHub non présente.')
    if not (workspace/'.git').is_dir():
        try:
            marker = json.loads((workspace/SOURCE_MARKER).read_text(encoding='utf-8'))
        except (OSError, ValueError, TypeError):
            fail('Source GitHub non vérifiée.')
        if marker != {'run_id': doc.get('run_id'), 'commit_sha': doc.get('commit_sha')}:
            fail('Source GitHub ne correspond pas au déploiement demandé.')
    relative=doc['build'].get('root','')
    if not isinstance(relative,str) or relative.startswith('/') or '\\' in relative or any(p in ('','.','..') for p in relative.split('/') if relative):
        fail('Répertoire source invalide.')
    path=(workspace/relative).resolve()
    if not path.is_relative_to(workspace) or not path.is_dir():fail('Répertoire de build introuvable.')
    return path


def send_security_report(doc, kind, report):
    base = os.environ['AUTOKOM_API_BASE'].rstrip('/')
    rid = doc['run_id']
    payload = json.dumps(report, separators=(',', ':')).encode()
    epoch = str(int(time.time()))
    digest = hashlib.sha256(payload).hexdigest()
    key = os.environ['AUTOKOM_RUNNER_SHARED_KEY'].encode()
    proof = hmac.new(key, f'autokom-{kind}:v1:{epoch}:{rid}:{digest}'.encode(),
                     hashlib.sha256).hexdigest()
    req = Request(base + f'/api/internal/runner/deployments/{rid}/{kind}/',
                  data=payload, headers={'Content-Type': 'application/json',
                  'X-Autokom-Runner-Time': epoch, 'X-Autokom-Runner-Signature': proof},
                  method='POST')
    with build_opener(NoRedirect()).open(req, timeout=10) as response:
        if response.status not in (200, 201):
            raise ValueError('Rapport refusé.')
        if kind == 'dast':
            return json.loads(response.read(4096))['data']['status']


def security_scan_dependencies(doc, path):
    from autokom_sca_remediation import NPM_PROFILES, RemediationInputError, repair_lock, scan_tree, summary, targeted_overrides, validate_npm
    before = scan_tree(path, execute)
    count, secrets, rows = before
    applied_overrides = {}
    after = None
    cfg = doc['build']
    profile = cfg.get('profile') or ('vite' if cfg.get('method') == 'STATIC' else '')
    is_npm = cfg.get('method') in ('STATIC','AUTO') and profile in NPM_PROFILES
    if count and not secrets and is_npm:
        lock = path/'package-lock.json'
        with tempfile.TemporaryDirectory(prefix='autokom-lock-') as folder:
            staged = Path(folder)
            try:
                for name in ('package.json','package-lock.json'):
                    src = path/name
                    if src.is_symlink() or not src.is_file() or src.stat().st_size > 8*1024**2:
                        raise ValueError('Manifeste npm non pris en charge.')
                    shutil.copyfile(src, staged/name)
                package = path/'package.json'
                original = {p.name:p.read_bytes() for p in (package,lock)}
                overrides = targeted_overrides(validate_npm(staged), rows)
                for attempt, options in [('npm audit fix', {}), ('npm update', {'refresh':True})] + (
                        [('correctifs ciblés Trivy', {'targeted':overrides})] if overrides else []):
                    for name,data in original.items():
                        (staged/name).write_bytes(data)
                    accepted = False
                    try:
                        buildkit_preflight()
                        print(f'AUTOKOM_LOG: Tentative de correction compatible · {attempt}.', flush=True)
                        if repair_lock(staged, staged, execute, **options):
                            for p in (package,lock):
                                p.write_bytes((staged/p.name).read_bytes())
                            after = scan_tree(path, execute)
                            accepted = not any(after[:2])
                            if accepted:
                                applied_overrides = options.get('targeted', {})
                                break
                            print(f'AUTOKOM_LOG: Nouveau scan Trivy · {after[0]} alerte(s) bloquante(s).', flush=True)
                        else:
                            print('AUTOKOM_LOG: npm n’a proposé aucun changement de lockfile.', flush=True)
                    except RemediationInputError as exc:
                        print(f'AUTOKOM_LOG: Correction npm non applicable · {exc}.', flush=True)
                        break
                    except (OSError, ValueError, TypeError, AttributeError, SystemExit):
                        print(f'AUTOKOM_LOG: Correction {attempt} non confirmée · build isolé ou rescan indisponible.', flush=True)
                    finally:
                        if not accepted:
                            for p in (package,lock):
                                p.write_bytes(original[p.name])
            except (OSError, ValueError, TypeError, AttributeError):
                print('AUTOKOM_LOG: Correction npm compatible indisponible pour cette version.', flush=True)
    report = summary(before, after, path/'package-lock.json', applied_overrides=applied_overrides)
    report['npm'] = is_npm
    if doc.get('sast_reports') is True:
        try:
            send_security_report(doc, 'sca', report)
        except (OSError, ValueError, KeyError):
            if report['remediated']:
                fail('Correction npm non publiée : rapport de sécurité non enregistré.')
            print('AUTOKOM_LOG: Rapport de dépendances indisponible.', flush=True)
    elif report['remediated']:
        fail('Correction npm non publiée : collecte des rapports désactivée.')
    if report['remediated']:
        print('AUTOKOM_LOG: %d alerte(s) Trivy corrigée(s) dans le build. Reporter le correctif dans GitHub.' % count, flush=True)
    elif count or secrets:
        fail('Trivy bloque : %d vulnérabilité(s) restante(s), %d secret(s). Consulter le rapport de sécurité.' %
             (report['remaining'], report['secrets']))


def jenkins_dast(doc):
    stage('dast', 'RUNNING')
    deadline = time.monotonic() + 300
    while time.monotonic() < deadline:
        try:
            status = send_security_report(doc, 'dast', {})
        except (OSError, ValueError, TypeError, KeyError):
            time.sleep(5)
            continue
        if status == 'JENKINS_DAST_PASSED':
            stage('dast', 'SUCCESS')
            print('AUTOKOM_LOG: DAST privé terminé · l’activation reste sous contrôle du broker.', flush=True)
            return
        if status == 'JENKINS_DAST_DEFERRED':
            stage('dast', 'SKIPPED')
            print('AUTOKOM_LOG: DAST privé non concluant sans variables live · contrôle AUTOKOM obligatoire.', flush=True)
            raise SystemExit(12)
        if status == 'JENKINS_DAST_FAILED':
            break
        time.sleep(5)
    stage('dast', 'FAILED')
    fail('DAST privé non confirmé. Le build ne sera pas activé.')

def _sast_checkpoint(doc, path):
    # Jenkins checkout is isolated per executor and cleaned before each build.
    return path / ('.autokom-semgrep-' + doc['run_id'] + '.json')


def _semgrep_env():
    return {key: os.environ[key] for key in ('PATH', 'LANG', 'LC_ALL') if key in os.environ}


def split_semgrep(doc):
    from autokom_sast_report import scan_semgrep
    path = source(doc)
    rules = os.getenv('AUTOKOM_SEMGREP_RULES', '/usr/local/share/autokom-security/client-semgrep-rules.yml')
    stage('sast', 'RUNNING')
    try:
        report, code = scan_semgrep(path, rules, _semgrep_env())
        checkpoint = _sast_checkpoint(doc, path)
        # Ignore source-provided content at this reserved path. Never follow it.
        if checkpoint.is_symlink() or checkpoint.is_file():
            checkpoint.unlink()
        fd = os.open(checkpoint, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump({'report':report, 'code':code}, stream)
    except (OSError, ValueError, TypeError, AttributeError, subprocess.SubprocessError):
        stage('sast', 'FAILED')
        if doc.get('sast_reports') is True:
            try:
                send_security_report(doc,'sast',{'count':0,'rules':{},'ai':{'status':'DISABLED','analyzed':0},
                                                  'scan_failed':True})
            except (OSError, ValueError, KeyError):
                print('AUTOKOM_LOG: Rapport d’échec SAST indisponible.', flush=True)
        fail('Le contrôle Semgrep n’a pas produit de rapport valide.')
    stage('sast', 'FAILED' if code else 'SUCCESS')
    if code:
        # The next stage records the advisory inference even on a blocked run.
        print('AUTOKOM_LOG: Semgrep a signalé des résultats bloquants.', flush=True)
    return code


def split_deepsast(doc):
    from autokom_sast_report import infer_locations
    path = source(doc)
    checkpoint = _sast_checkpoint(doc, path)
    stage('deepsast', 'RUNNING')
    try:
        if checkpoint.is_symlink() or not checkpoint.is_file() or checkpoint.stat().st_size > 65536:
            raise ValueError
        saved = json.loads(checkpoint.read_text(encoding='utf-8'))
        checkpoint.unlink()
        report, code = saved['report'], saved['code']
        locations = report.pop('locations')
        shared = Path('/opt/autokom-deepsast')
        enabled = (shared/'ready').is_file()
        ai = infer_locations(path, locations, _semgrep_env(),
             str(shared/'venv/bin/python') if enabled else None, str(shared/'model') if enabled else None)
        report['ai'] = ai
        result = {'COMPLETE':'SUCCESS', 'UNAVAILABLE':'FAILED'}.get(ai['status'], 'SKIPPED')
        stage('deepsast', result)
        if result == 'SUCCESS':
            print('AUTOKOM_LOG: DeepSAST · inférence locale terminée · %d extrait(s).' % ai['analyzed'], flush=True)
        elif result == 'FAILED':
            print('AUTOKOM_LOG: DeepSAST indisponible. Vérifier autokom devsecops check.', flush=True)
        else:
            print('AUTOKOM_LOG: DeepSAST non exécuté · modèle absent ou aucun extrait compatible.', flush=True)
        if doc.get('sast_reports') is True:
            try:
                send_security_report(doc, 'sast', report)
            except (OSError, ValueError, KeyError):
                print('AUTOKOM_LOG: Rapport SAST indisponible. Le verdict Semgrep est conservé.', flush=True)
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        stage('deepsast', 'FAILED')
        fail('Rapport Semgrep manquant ou invalide.')
    # The verdict is deliberately delayed until both Jenkins stages have reported.
    return code, result


def scan(doc,kind):
    mode=doc.get('mode')
    if mode=='DEVOPS':
        stage(kind,'SKIPPED');print('AUTOKOM_TECH:Mode DevOps : scanner non requis.',flush=True);return
    if mode!='DEVSECOPS' or kind not in ('sast','sca'):
        fail('Mode DevSecOps ou type de scanner invalide.')
    path=source(doc);stage(kind,'RUNNING')
    tool='semgrep' if kind=='sast' else 'trivy'
    try:
        if not shutil.which(tool):
            fail('DevSecOps indisponible : scanner '+tool+' absent du builder isolé.')
        if kind=='sast':
            rules=os.getenv('AUTOKOM_SEMGREP_RULES',
                '/usr/local/share/autokom-security/client-semgrep-rules.yml')
            if not Path(rules).is_file() or not os.access(rules,os.R_OK):
                fail('DevSecOps indisponible : règles Semgrep approuvées illisibles.')
            print('AUTOKOM_TECH:DevSecOps : analyse SAST Semgrep en cours.',flush=True)
            if doc.get('sast_reports') is not True and os.getenv('AUTOKOM_SAST_REPORTS') != '1':
                execute(['semgrep','scan','--metrics','off','--config',rules,'--error',str(path)])
            else:
                from autokom_sast_report import collect
                safe_env = {name: os.environ[name] for name in ('PATH', 'LANG', 'LC_ALL') if name in os.environ}
                try:
                    shared = Path('/opt/autokom-deepsast')
                    enabled = (shared / 'ready').is_file()
                    report, exit_code = collect(path, rules, safe_env,
                        str(shared / 'venv/bin/python') if enabled else None,
                        str(shared / 'model') if enabled else None,
                        on_inference=lambda: stage('deepsast', 'RUNNING'))
                except (OSError, ValueError, TypeError, AttributeError, subprocess.SubprocessError):
                    fail('Le contrôle Semgrep n’a pas produit de rapport valide.')
                ai = report['ai']
                if ai['status'] == 'COMPLETE':
                    print('AUTOKOM_LOG: DeepSAST · inférence locale terminée · %d extrait(s).' % ai['analyzed'], flush=True)
                    stage('deepsast', 'SUCCESS')
                elif ai['status'] == 'UNAVAILABLE':
                    print('AUTOKOM_LOG: DeepSAST · inférence indisponible. Vérifier autokom devsecops check.', flush=True)
                    stage('deepsast', 'FAILED')
                else:
                    print('AUTOKOM_LOG: DeepSAST · aucun extrait compatible ou modèle non installé.', flush=True)
                    stage('deepsast', 'SKIPPED')
                try:
                    send_security_report(doc, 'sast', report)
                    print('AUTOKOM_LOG: Résumé SAST enregistré. DeepSAST reste consultatif.', flush=True)
                except (OSError, ValueError):
                    print('AUTOKOM_LOG: Rapport SAST indisponible. Le verdict Semgrep est conservé.', flush=True)
                if exit_code:
                    fail('Semgrep a détecté des résultats bloquants. Consulter le résumé SAST.')
        else:
            print('AUTOKOM_TECH:DevSecOps : analyse SCA et secrets Trivy en cours.',flush=True)
            try:
                security_scan_dependencies(doc, path)
            except (OSError, ValueError, TypeError, AttributeError):
                fail('Le contrôle Trivy n’a pas produit de rapport valide.')
    except SystemExit:
        stage(kind,'FAILED')
        raise
    stage(kind,'SUCCESS')



def public_vite_build_args(doc):
    """The runner accepts only values explicitly marked as public by Django.

    Never interpolate values into Dockerfile source or execute them through a shell.
    """
    values = doc.get('public_build_variables', {})
    if not isinstance(values, dict) or len(values) > 40:
        fail('Configuration de variables Vite publiques invalide.')
    args = []
    declarations = []
    for key, value in sorted(values.items()):
        if not re.fullmatch(r'VITE_[A-Z][A-Z0-9_]{0,79}', key) or re.search(r'SECRET|PASSWORD|TOKEN|PRIVATE|CREDENTIAL|API_KEY|ACCESS_KEY|SESSION|AUTH_KEY|SERVICE_ROLE_KEY|DATABASE_URL|REDIS_URL|DB_URL|DB_URI|MONGODB_URI|CONNECTION_STRING|DSN', key):
            fail('Nom de variable Vite publique interdit.')
        if not isinstance(value, str) or len(value) > 1024 or any(ord(char) < 32 or ord(char) == 127 for char in value):
            fail('Valeur de variable Vite publique invalide.')
        declarations.append('ARG '+key+'\n')
        args.extend(['--opt', 'build-arg:'+key+'='+value])
    return ''.join(declarations), args

# The GitHub checkout may contain committed node_modules from Windows or another
# platform. Never copy those files on top of dependencies installed by npm ci:
# a non-executable node_modules/.bin/vite otherwise causes exit code 126.
VITE_CONTEXT_EXCLUDES = frozenset({
    '.git', '.github', '.ssh', '.aws', '.npmrc', SOURCE_MARKER, '.env', '.env.local', '.env.production',
    '.env.development', 'node_modules', 'dist', 'build', 'out', '.next', '.nuxt',
    '.turbo', '.vite', 'coverage', '.cache', '.venv', 'venv', '__pycache__', '.pytest_cache', 'vendor', 'target', '.gradle', '.mvn/wrapper', 'bootstrap/cache',
})


def prepare_vite_build_context(source_dir, destination):
    """Create a disposable BuildKit context without generated dependencies.

    The checked-out repository and user-defined Dockerfile are never modified.
    Preserve ordinary source files and symlinks; shutil.copytree must not follow
    symlinks outside the checkout. Only the trusted AUTOKOM Dockerfile is used.
    """
    def exclude_generated(_directory, names):
        return [name for name in names if name in VITE_CONTEXT_EXCLUDES or name.startswith('.env.') or name.endswith(('.pem','.key','.p12','.pfx'))]

    try:
        shutil.copytree(source_dir, destination, symlinks=True, ignore=exclude_generated)
        # Source .dockerignore cannot override AUTOKOM trusted build recipe.
        ignorefile = destination / '.dockerignore'
        if ignorefile.is_symlink() or ignorefile.is_file():
            ignorefile.unlink()
        elif ignorefile.exists():
            fail('Fichier .dockerignore du projet invalide.')
        ignorefile.write_text(
            '.git\nnode_modules\n.env\n.env.*\n*.pem\n*.key\n', encoding='utf-8')
    except (OSError, shutil.Error) as exc:
        fail('Préparation du contexte frontend impossible; vérifier les fichiers du dépôt GitHub.')


def prepare_dockerfile_build_context(source_dir, destination):
    """Stage Git source modes without changing the isolated Jenkins workspace.

    Git only records regular/executable files; the agent's UMask=0077 is a
    host privacy policy, not part of the customer's image. BuildKit COPY
    preserves modes, while the runtime deliberately runs as UID 10001.
    Keep the enclosing temporary directory private, do not follow symlinks,
    preserve Dockerfile/.dockerignore contents and avoid widening Git metadata,
    credential-like paths or the platform's private source marker.
    """
    try:
        shutil.copytree(source_dir, destination, symlinks=True)
        changed = 0
        def private_mode(name):
            return (name in {'.git', '.ssh', '.aws', '.npmrc', '.netrc', '.env', SOURCE_MARKER}
                    or name.startswith('.env.') or name.lower().endswith(('.pem', '.key', '.p12', '.pfx')))

        for directory, dirs, files in os.walk(destination, topdown=True, followlinks=False):
            root = Path(directory)
            # Git metadata retains its original permissions and contents for
            # Dockerfiles that intentionally use it; never traverse it here.
            dirs[:] = [d for d in dirs if not private_mode(d) and not (root/d).is_symlink()]
            mode = stat.S_IMODE(root.lstat().st_mode)
            if mode != 0o755:
                root.chmod(0o755)
                changed += 1
            for name in files:
                if private_mode(name):
                    continue
                item = root/name
                mode = item.lstat().st_mode
                if not stat.S_ISREG(mode):
                    continue
                canonical = 0o755 if mode & stat.S_IXUSR else 0o644
                if stat.S_IMODE(mode) != canonical:
                    item.chmod(canonical)
                    changed += 1
        return changed
    except (OSError, shutil.Error):
        fail('Préparation des permissions du contexte Dockerfile impossible.')


def protect_static_html_context(destination):
    # Public static assets only; never serve source or deployment secrets.
    allowed = {'.html','.htm','.css','.js','.mjs','.json','.txt','.xml',
        '.webmanifest','.svg','.png','.jpg','.jpeg','.gif','.webp','.avif',
        '.ico','.bmp','.woff','.woff2','.ttf','.otf','.eot','.wasm','.pdf',
        '.mp4','.mp3','.webm','.ogg','.wav','.map'}
    for item in sorted(destination.rglob('*'), key=lambda entry: len(entry.parts), reverse=True):
        if item.name == 'autokom-nginx.conf':
            continue
        if item.is_symlink():
            item.unlink()
        elif item.is_file() and (item.name.startswith('.') or item.suffix.lower() not in allowed):
            item.unlink()
        elif item.is_dir() and not any(item.iterdir()):
            item.rmdir()



def build(doc):
    stage('build','RUNNING')
    path=source(doc)
    cfg=doc['build']
    lock_digest = doc.get('remediated_lock_sha256')
    if lock_digest:
        from autokom_sca_remediation import MAX_LOCK
        lock = path/'package-lock.json'
        if (lock.is_symlink() or not lock.is_file() or lock.stat().st_size > MAX_LOCK or
                hashlib.sha256(lock.read_bytes()).hexdigest() != lock_digest):
            fail('Lockfile différent de celui validé par Trivy. Compilation refusée.')
    manifest_digest = doc.get('remediated_manifest_sha256')
    if manifest_digest:
        package = path/'package.json'
        if (package.is_symlink() or not package.is_file() or package.stat().st_size > 65536 or
                hashlib.sha256(package.read_bytes()).hexdigest() != manifest_digest):
            fail('Manifeste npm différent de celui validé par Trivy. Compilation refusée.')
    profile = cfg.get('profile') or ('vite' if cfg['method'] == 'STATIC' else '')
    if not isinstance(profile, str):
        fail('Recette frontend invalide.')
    if cfg['method'] not in ('DOCKERFILE', 'STATIC', 'AUTO'):
        fail('Méthode de compilation non prise en charge.')
    if cfg['method'] == 'DOCKERFILE' and (cfg.get('start_command') or cfg.get('build_command')):
        fail('Commande personnalisée non autorisée pour le runner Dockerfile actuel.')
    if cfg['method'] == 'STATIC' and profile not in STATIC_PROFILES:
        fail('Recette statique non autorisée.')
    if cfg['method'] == 'AUTO' and profile != 'next_server' and profile not in BACKEND_PROFILES:
        fail('La recette serveur automatique demandée est inconnue.')
    # SQLite is permitted but warnings must survive UI bypass and appear in the Jenkins log.
    if cfg.get('runtime') in ('PYTHON', 'NODE', 'JAVA', 'PHP') or profile in BACKEND_PROFILES:
        try:
            warning = sqlite_storage_warning(path)
            if warning:
                print('AUTOKOM_LOG:AVERTISSEMENT_STOCKAGE_SQLITE ' + warning, flush=True)
        except (ValueError, OSError):
            print('AUTOKOM_LOG:Contrôle SQLite non concluant ; vérifier la persistance des données.', flush=True)
    rid=doc['run_id']
    artifact_dir=Path(os.getenv('AUTOKOM_ARTIFACT_DIR','/var/lib/autokom/build-artifacts'))
    if not artifact_dir.is_dir() or artifact_dir.is_symlink():fail('Répertoire d’artefacts non préparé.')
    dest=artifact_dir/(rid+'.tar')
    if dest.exists() or dest.is_symlink():fail('Artefact déjà existant; pas de remplacement.')
    dockerfile=cfg.get('dockerfile') or 'Dockerfile'
    if not isinstance(dockerfile,str) or dockerfile.startswith('/') or '\\' in dockerfile or '..' in dockerfile.split('/'):
        fail('Dockerfile non autorisé.')
    if cfg['method'] == 'DOCKERFILE':
        file=(path/dockerfile).resolve()
        if not file.is_relative_to(path) or not file.is_file():
            fail('Dockerfile introuvable pour le build demandé.')
    elif profile == 'vite':
        if cfg.get('start_command'):
            fail('Commande de démarrage personnalisée non autorisée pour Vite.')
        if cfg.get('runtime') != 'STATIC' or cfg.get('output_directory') != 'dist' or cfg.get('port') != 8080:
            fail('Configuration Vite statique invalide.')
        try:
            _, build_script = validate_profile_source(path, profile, cfg)
        except ValueError as exc:
            fail(str(exc))
        # Base images are provisioned by BuildKit and should be digest-pinned in production.
        # Only the trusted AUTOKOM recipe is executed, never an arbitrary user path.
        vite_arg_lines, vite_build_args = public_vite_build_args(doc)
        recipe = (
            'FROM node:22-alpine AS builder\n'
            'WORKDIR /app\n'
            + vite_arg_lines
            + 'COPY package.json package-lock.json ./\n'
            + install_step(doc.get('mode'))
            + 'RUN cp package-lock.json /tmp/autokom-effective-package-lock.json\n'
            + 'COPY . .\n'
            + 'RUN cp /tmp/autokom-effective-package-lock.json package-lock.json\n'
            f'RUN npm run {build_script}\n'
            'RUN printf "%s\\n" "server {" "listen 8080;" "server_name _;" '
            '"root /usr/share/nginx/html;" "index index.html;" '
            '"location / { try_files \\$uri \\$uri/ /index.html; }" '
            '"add_header X-Content-Type-Options nosniff always;" "}" > /tmp/autokom-nginx.conf\n'
            'FROM nginxinc/nginx-unprivileged:1.29-alpine\n'
            'USER root\n'
            'COPY --chmod=0644 --from=builder /tmp/autokom-nginx.conf /etc/nginx/conf.d/default.conf\n'
            'RUN chmod 0755 /etc/nginx /etc/nginx/conf.d && chmod 0644 /etc/nginx/nginx.conf /etc/nginx/mime.types\n'
            'COPY --chown=10001:10001 --from=builder /app/dist/ /usr/share/nginx/html/\n'
            'USER 10001:10001\nRUN nginx -t\nEXPOSE 8080\n'
        )
    else:
        if profile in BACKEND_PROFILES:
            try:
                # The execution mode is backend-controlled, not from the repository.
                cfg = {**cfg, 'autokom_mode': doc.get('mode')}
                recipe, accompanying = backend_recipe(profile, path, cfg)
                frontend_args = []
            except (ValueError, OSError) as exc:
                fail(str(exc))
        else:
            if cfg.get('port') != 8080 or cfg.get('runtime') != ('NODE' if profile == 'next_server' else 'STATIC'):
                fail('Port et runtime frontend non conformes à la recette autorisée.')
            try:
                validate_profile_source(path, profile, cfg)
                recipe, frontend_args = frontend_recipe(profile, cfg, doc)
            except ValueError as exc:
                fail(str(exc))
    buildkit_preflight()
    image_prefix = 'autokom-preprod-local' if os.getenv('AUTOKOM_RUNNER_PROFILE') == 'preprod' else 'autokom-local'
    with tempfile.NamedTemporaryFile(dir=artifact_dir,prefix='.building-',suffix='.tar',delete=False) as tmp:
        temp=Path(tmp.name)
    try:
        if cfg['method'] in ('STATIC', 'AUTO'):
            with tempfile.TemporaryDirectory(prefix='autokom-frontend-build-') as trusted_dir:
                trusted_root = Path(trusted_dir)
                trusted_dockerfile = trusted_root/'recipe'
                trusted_context = trusted_root/'context'
                trusted_dockerfile.mkdir()
                prepare_vite_build_context(path, trusted_context)
                if profile == 'html':
                    protect_static_html_context(trusted_context)
                if profile in BACKEND_PROFILES:
                    # The generated Nginx/PHP config is always supplied by AUTOKOM.
                    for name, value in accompanying.items():
                        target = trusted_context / name
                        if target.is_symlink() or target.is_file(): target.unlink()
                        elif target.exists(): fail('Fichier réservé AUTOKOM dans le contexte.')
                        target.write_text(value, encoding='utf-8')
                if profile not in BACKEND_PROFILES and profile != 'vite':
                    # The only nginx configuration in the container comes from AUTOKOM.
                    conf = trusted_context / 'autokom-nginx.conf'
                    if conf.is_symlink() or conf.is_file():
                        conf.unlink()
                    elif conf.exists():
                        fail('Configuration Nginx du contexte invalide.')
                    conf.write_text(static_server_config(), encoding='utf-8')
                (trusted_dockerfile/'Dockerfile').write_text(recipe, encoding='utf-8')
                execute(['buildctl','build','--frontend','dockerfile.v0',
                         '--local','context='+str(trusted_context),
                         '--local','dockerfile='+str(trusted_dockerfile),
                         '--opt','filename=Dockerfile',
                         *(vite_build_args if profile == 'vite' else frontend_args),
                         '--output','type=docker,name='+image_prefix+':'+rid+',dest='+str(temp)],timeout=1800)
        else:
            # A separate 0700 parent keeps staged source inaccessible on the
            # host even though the context carries standard Git file modes.
            # Only the build context is normalized, never runtime privileges.
            with tempfile.TemporaryDirectory(prefix='autokom-dockerfile-build-') as private_dir:
                context = Path(private_dir)/'context'
                changed = prepare_dockerfile_build_context(path, context)
                staged_file = context/file.relative_to(path)
                print(f'AUTOKOM_LOG: Contexte Dockerfile préparé (permissions Git normalisées : {changed}).', flush=True)
                execute(['buildctl','build','--frontend','dockerfile.v0',
                         '--local','context='+str(context),'--local','dockerfile='+str(staged_file.parent),
                         '--opt','filename='+staged_file.name,
                         '--output','type=docker,name='+image_prefix+':'+rid+',dest='+str(temp)],timeout=1800)
        if not 1024<=temp.stat().st_size<=8*1024**3:fail('Artefact Docker vide ou trop volumineux.')
        os.chmod(temp,0o640)
        os.rename(temp,dest)
    finally:
        temp.unlink(missing_ok=True)
    stage('build','SUCCESS')


def main():
    if len(sys.argv)!=2 or sys.argv[1] not in ('metadata','metadata-line','mode','private-source','sast','sast-semgrep','deepsast','sca','build','dast'):
        fail('Phase de build inconnue.')
    doc=manifest()
    if sys.argv[1]=='metadata':
        print(json.dumps({'repo':doc['repository'],'sha':doc['commit_sha']}))
    elif sys.argv[1]=='metadata-line':
        # Strict single-line protocol; repo and SHA are validated in manifest().
        print(f"{doc['repository']} {doc['commit_sha']}")
    elif sys.argv[1] == 'mode':
        print(doc['mode'])
    elif sys.argv[1] == 'private-source':private_source(doc)
    elif sys.argv[1] in ('sast-semgrep','deepsast','dast'):
        if doc['mode'] != 'DEVSECOPS':
            fail('Ce contrôle est réservé au mode DevSecOps.')
        if sys.argv[1] == 'sast-semgrep':
            if split_semgrep(doc): raise SystemExit(10)
        elif sys.argv[1] == 'deepsast':
            _, result = split_deepsast(doc)
            if result == 'FAILED': raise SystemExit(11)
            if result == 'SKIPPED': raise SystemExit(12)
        else:
            jenkins_dast(doc)
    elif sys.argv[1] in ('sast','sca'):scan(doc,sys.argv[1])
    else:build(doc)

if __name__=='__main__':main()
