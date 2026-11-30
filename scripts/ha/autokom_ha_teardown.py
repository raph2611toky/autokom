#!/usr/bin/env python3
"""Conservative removal of AUTOKOM's GCP regional HA runtime resources.

The main AUTOKOM VM and its local containers/Nginx/TLS are preserved.
The GCS state bucket, Artifact Registry, instance templates and HA service account are deliberately preserved. DNS records are never modified.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'lib'))
from autokom_ha_feature import (
    set_enabled as set_ha_feature_enabled,
    suspend_units as suspend_ha_units,
)

PROJECT = 'plucky-stacker-480421-c4'
REGION = 'us-central1'
MIG = 'autokom-ha-rmig'
AUTOSCALER = 'autokom-ha-autoscaler'
PRIMARY = 'instance-20261028-090021'
PRIMARY_ZONE = 'us-central1-a'
SERVICE_ACCOUNT = f'autokom-ha-vm@{PROJECT}.iam.gserviceaccount.com'
WORKER_RE = re.compile(r'autokom-ha-web-[a-z0-9-]{3,25}\\Z')
TEMPLATE_RE = re.compile(r'autokom-ha-tpl-[a-z0-9-]{4,40}\\Z')
APP_BACKEND_RE = re.compile(r'ak-b-[a-f0-9]{12}-[a-f0-9]{12}\\Z')
APP_HEALTH_RE = re.compile(r'ak-h-[a-f0-9]{12}-[a-f0-9]{12}\\Z')
APP_NEG_RE = re.compile(r'ak-n-[a-f0-9]{12}-[a-f0-9]{12}\\Z')
DOMAIN_RE = re.compile(r'(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\\.)+[a-z]{2,63}\\Z')


class TeardownError(RuntimeError):
    pass


def _gcloud(args, *, missing_ok=False, json_output=False):
    argv = ['gcloud', *args, f'--project={PROJECT}', '--quiet']
    env = {**os.environ, 'CLOUDSDK_CORE_DISABLE_PROMPTS': '1'}
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=120,
                              check=False, env=env)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise TeardownError('gcloud indisponible ou délai dépassé.') from exc
    if proc.returncode:
        detail = (proc.stderr or proc.stdout or '').strip()
        if missing_ok and any(marker in detail.lower() for marker in
                               ('not found', 'was not found', 'notfound', 'not_found', 'does not exist')):
            return None
        raise TeardownError('Commande GCP refusée/échouée : ' + ' '.join(args[:4]) +
                            ' · ' + detail[-360:])
    if json_output:
        try:
            return json.loads(proc.stdout or 'null')
        except ValueError as exc:
            raise TeardownError('Réponse JSON GCP illisible : ' + ' '.join(args[:3])) from exc
    return proc.stdout


def _list(*args):
    return _gcloud([*args, '--format=json'], json_output=True) or []


def _name(row):
    return str(row.get('name') or '')


def _zone(row):
    raw = row.get('zone') or row.get('zoneUri') or ''
    return str(raw).rstrip('/').rsplit('/', 1)[-1] if raw else ''


def _external_ip(instance):
    for nic in instance.get('networkInterfaces', []) or []:
        for access in nic.get('accessConfigs', []) or []:
            if access.get('natIP'):
                return str(access['natIP'])
    return ''


def _domains():
    state = Path('/var/lib/autokom/client-runtime')
    hosts = []
    if state.is_dir() and not state.is_symlink():
        for file in state.glob('domain-owner-*.txt'):
            if file.is_symlink() or not file.is_file() or file.stat().st_uid != 0:
                continue
            host = file.name[len('domain-owner-'):-len('.txt')]
            if DOMAIN_RE.fullmatch(host):
                hosts.append(host)
    return sorted(set(hosts))[:200]


def inventory():
    primary = _gcloud(['compute', 'instances', 'describe', PRIMARY,
                       f'--zone={PRIMARY_ZONE}', '--format=json'], json_output=True)
    if not isinstance(primary, dict) or primary.get('status') != 'RUNNING':
        raise TeardownError('Le serveur principal doit exister et être RUNNING ; suppression refusée.')
    primary_ip = _external_ip(primary)
    if not primary_ip:
        raise TeardownError('IP publique du serveur principal introuvable ; suppression du LB refusée.')

    mig = _gcloud(['compute', 'instance-groups', 'managed', 'describe', MIG,
                   f'--region={REGION}', '--format=json'],
                  missing_ok=True, json_output=True)
    if mig and mig.get('baseInstanceName') != 'autokom-ha-web':
        raise TeardownError('Le MIG existe mais son baseInstanceName est inattendu ; suppression refusée.')

    members_doc = (_gcloud(['compute', 'instance-groups', 'managed', 'list-instances', MIG,
                            f'--region={REGION}', '--format=json'],
                           missing_ok=True, json_output=True) if mig else []) or []
    member_names = set()
    member_zones = {}
    for row in members_doc:
        resource = str(row.get('instance') or '')
        name = resource.rsplit('/', 1)[-1]
        zone = _zone(row) or (resource.split('/zones/', 1)[1].split('/', 1)[0]
                              if '/zones/' in resource else '')
        if not WORKER_RE.fullmatch(name) or not zone.startswith(REGION + '-'):
            raise TeardownError('Membre inattendu dans le MIG : suppression automatique refusée.')
        if name == PRIMARY:
            raise TeardownError('Le serveur principal apparaît dans le MIG : suppression refusée.')
        member_names.add(name)
        member_zones[name] = zone
    if mig and int(mig.get('targetSize') or 0) > len(member_names):
        raise TeardownError('Le MIG annonce plus de VM que la liste des membres ; attendre la stabilisation avant suppression.')

    instances = _list('compute', 'instances', 'list')
    orphan_workers = []
    untagged_worker_like = []
    for row in instances:
        name = _name(row)
        zone = _zone(row)
        tags = set((row.get('tags') or {}).get('items') or [])
        if WORKER_RE.fullmatch(name) and name not in member_names and zone.startswith(REGION + '-'):
            if 'autokom-ha-backend' in tags:
                orphan_workers.append({'name': name, 'zone': zone})
            else:
                untagged_worker_like.append(name)
    if untagged_worker_like:
        raise TeardownError('VM autokom-ha-web-* non membre sans tag HA : vérifier manuellement avant nettoyage.')
    worker_names = member_names | {item['name'] for item in orphan_workers}

    autoscaler = _gcloud(['compute', 'autoscalers', 'describe', AUTOSCALER,
                          f'--region={REGION}', '--format=json'],
                         missing_ok=True, json_output=True)

    forwarding = [r for r in _list('compute', 'forwarding-rules', 'list', '--global')
                  if _name(r) in {'autokom-ha-http', 'autokom-ha-https'}]
    http_proxies = [r for r in _list('compute', 'target-http-proxies', 'list')
                    if _name(r) == 'autokom-ha-http-proxy']
    https_proxies = [r for r in _list('compute', 'target-https-proxies', 'list')
                     if _name(r) == 'autokom-ha-https-proxy']
    ssl_certificates = [r for r in _list('compute', 'ssl-certificates', 'list', '--global')
                        if _name(r) == 'autokom-ha-cert']
    url_maps = [r for r in _list('compute', 'url-maps', 'list', '--global')
                if _name(r) == 'autokom-ha-map']
    backends = [r for r in _list('compute', 'backend-services', 'list', '--global')
                if _name(r) == 'autokom-ha-backend' or APP_BACKEND_RE.fullmatch(_name(r))]
    health_checks = [r for r in _list('compute', 'health-checks', 'list', '--global')
                     if _name(r) == 'autokom-ha-health' or APP_HEALTH_RE.fullmatch(_name(r))]
    negs = [r for r in _list('compute', 'network-endpoint-groups', 'list')
            if APP_NEG_RE.fullmatch(_name(r))]
    addresses = [r for r in _list('compute', 'addresses', 'list', '--global')
                 if _name(r) == 'autokom-ha-lb-ip']
    firewalls = [r for r in _list('compute', 'firewall-rules', 'list')
                 if _name(r) in {'autokom-ha-allow-lb', 'autokom-ha-deny-other-ingress'}]
    templates = [r for r in _list('compute', 'instance-templates', 'list')
                 if TEMPLATE_RE.fullmatch(_name(r))]

    routers = _gcloud(['compute', 'routers', 'describe', 'autokom-ha-router',
                       f'--region={REGION}', '--format=json'],
                      missing_ok=True, json_output=True)
    nat_names = [str(n.get('name')) for n in (routers or {}).get('nats', [])
                 if isinstance(n, dict) and n.get('name') == 'autokom-ha-nat']

    other_private_vms = []
    other_tagged_vms = []
    other_sa_vms = []
    for row in instances:
        name = _name(row)
        if name in worker_names:
            continue
        zone = _zone(row)
        if zone.startswith(REGION + '-') and not _external_ip(row):
            other_private_vms.append(name)
        tags = set((row.get('tags') or {}).get('items') or [])
        if 'autokom-ha-backend' in tags:
            other_tagged_vms.append(name)
        emails = {str(sa.get('email')) for sa in row.get('serviceAccounts', []) or []}
        if SERVICE_ACCOUNT in emails:
            other_sa_vms.append(name)

    sa = _gcloud(['iam', 'service-accounts', 'describe', SERVICE_ACCOUNT, '--format=json'],
                 missing_ok=True, json_output=True)

    return {
        'primary': {'name': PRIMARY, 'zone': PRIMARY_ZONE, 'status': primary.get('status'),
                    'ip': primary_ip},
        'mig': mig,
        'members': [{'name': name, 'zone': member_zones[name]} for name in sorted(member_names)],
        'orphan_workers': sorted(orphan_workers, key=lambda item: (item['zone'], item['name'])),
        'autoscaler': autoscaler,
        'forwarding': forwarding, 'http_proxies': http_proxies, 'https_proxies': https_proxies,
        'ssl_certificates': ssl_certificates, 'url_maps': url_maps, 'backends': backends, 'health_checks': health_checks, 'negs': negs,
        'addresses': addresses, 'firewalls': firewalls, 'templates': templates,
        'router': routers, 'nat_names': nat_names,
        'router_shared': bool((routers or {}).get('bgpPeers') or (routers or {}).get('interfaces')),
        'service_account': sa,
        'other_private_vms': sorted(other_private_vms),
        'other_tagged_vms': sorted(other_tagged_vms),
        'other_sa_vms': sorted(other_sa_vms),
        'domains': _domains(),
    }


def _print_inventory(doc):
    print('AUTOKOM HA · prévisualisation de suppression GCP')
    print(f"  Projet / région : {PROJECT} / {REGION}")
    print(f"  Serveur préservé : {doc['primary']['name']} · {doc['primary']['ip']} · {doc['primary']['status']}")
    print('  MIG régional : ' + ('présent' if doc['mig'] else 'absent'))
    print('  Autoscaler : ' + ('présent' if doc['autoscaler'] else 'absent'))
    for label, key in (
        ('VM du MIG', 'members'), ('VM worker orphelines', 'orphan_workers'),
        ('Règles de transfert LB', 'forwarding'), ('Proxies HTTP', 'http_proxies'),
        ('Proxies HTTPS', 'https_proxies'), ('Certificats HTTPS GCP', 'ssl_certificates'), ('URL maps', 'url_maps'),
        ('Backends', 'backends'), ('Health checks', 'health_checks'),
        ('NEG applicatifs', 'negs'), ('IP publique LB', 'addresses'),
        ('Règles firewall HA', 'firewalls'), ('Templates VM', 'templates'),
    ):
        values = doc[key]
        print(f'  {label} ({len(values)}) : ' +
              (', '.join(_name(x) if isinstance(x, dict) else x for x in values) or 'aucun'))
    if doc['router']:
        print('  Cloud Router : présent · NAT HA : ' + (', '.join(doc['nat_names']) or 'aucun'))
        if doc['router_shared']:
            print('  Cloud Router CONSERVÉ : interfaces ou peers BGP supplémentaires détectés.')
    else:
        print('  Cloud Router : absent')
    if doc['other_private_vms']:
        print('  NAT CONSERVÉ : autres VM privées dans ' + REGION + ' : ' +
              ', '.join(doc['other_private_vms']))
    if doc['other_tagged_vms']:
        print('  FIREWALL CONSERVÉ : autres VM portant le tag autokom-ha-backend : ' +
              ', '.join(doc['other_tagged_vms']))
    if doc['other_sa_vms']:
        print('  COMPTE DE SERVICE CONSERVÉ : utilisé par ' + ', '.join(doc['other_sa_vms']))
    print('  Templates et compte de service HA : conservés pour une future réactivation.')
    print('  Domaines AUTOKOM connus : ' + (', '.join(doc['domains']) or 'aucun fichier domain-owner trouvé'))
    print('  DNS : aucune modification automatique. Vérifier que chaque domaine pointe vers le serveur principal.')
    print('  Données HA conservées : bucket GCS et dépôt Artifact Registry.')


def _delete(args, label):
    print('  SUPPRESSION : ' + label, flush=True)
    _gcloud(args)


def _delete_if_exists(resource_rows, command, suffix):
    for row in resource_rows:
        name = _name(row)
        _delete([*command, name, *suffix], name)


def run(*, apply=False, domains_on_main=False):
    doc = inventory()
    _print_inventory(doc)
    if not apply:
        print('\nSimulation uniquement : aucune ressource ni configuration modifiée.')
        print('Pour appliquer : sudo autokom iac ha teardown --apply --domains-on-main')
        return 0

    if not domains_on_main:
        raise TeardownError('Confirmation DNS obligatoire : --domains-on-main.')
    if not sys.stdin.isatty():
        raise TeardownError('Confirmation destructive interactive obligatoire.')
    print('\nATTENTION : cette opération supprimera les workers HA et le Load Balancer.')
    print('Le serveur principal, ses conteneurs locaux, Nginx, Certbot, DNS, GCS et Artifact Registry seront conservés.')
    if input('Saisir SUPPRIMER-AUTOKOM-HA pour continuer : ').strip() != 'SUPPRIMER-AUTOKOM-HA':
        print('Opération annulée.')
        return 1

    # Disable the application/API gate before deleting any cloud resource.
    set_ha_feature_enabled(False)
    for item in suspend_ha_units():
        print('  ' + item)

    # Stop autoscaling first, then remove the regional group and its VMs.
    if doc['autoscaler']:
        _delete(['compute', 'autoscalers', 'delete', AUTOSCALER,
                 f'--region={REGION}', '--quiet'], AUTOSCALER)
    if doc['mig'] and doc['members']:
        member_names = ','.join(item['name'] for item in doc['members'])
        _delete(['compute', 'instance-groups', 'managed', 'delete-instances', MIG,
                 f'--instances={member_names}', f'--region={REGION}',
                 '--skip-instances-on-validation-error', '--quiet'],
                'VM gérées du MIG')
    if doc['mig']:
        _delete(['compute', 'instance-groups', 'managed', 'delete', MIG,
                 f'--region={REGION}', '--quiet'], MIG)
    # Remove only tagged, strictly named orphan workers in the HA region.
    for item in doc['orphan_workers']:
        _delete(['compute', 'instances', 'delete', item['name'],
                 f"--zone={item['zone']}", '--quiet'], item['name'])

    # Remove the LB front door before its URL map and backend dependencies.
    _delete_if_exists(doc['forwarding'], ['compute', 'forwarding-rules', 'delete'], ['--global', '--quiet'])
    _delete_if_exists(doc['http_proxies'], ['compute', 'target-http-proxies', 'delete'], ['--global', '--quiet'])
    _delete_if_exists(doc['https_proxies'], ['compute', 'target-https-proxies', 'delete'], ['--global', '--quiet'])
    _delete_if_exists(doc['ssl_certificates'], ['compute', 'ssl-certificates', 'delete'], ['--global', '--quiet'])
    _delete_if_exists(doc['url_maps'], ['compute', 'url-maps', 'delete'], ['--global', '--quiet'])
    _delete_if_exists(doc['backends'], ['compute', 'backend-services', 'delete'], ['--global', '--quiet'])
    _delete_if_exists(doc['health_checks'], ['compute', 'health-checks', 'delete'], ['--global', '--quiet'])
    for neg in doc['negs']:
        zone = _zone(neg)
        if zone.startswith(REGION + '-'):
            _delete(['compute', 'network-endpoint-groups', 'delete', _name(neg),
                     f'--zone={zone}', '--quiet'], _name(neg))
    _delete_if_exists(doc['addresses'], ['compute', 'addresses', 'delete'], ['--global', '--quiet'])

    # These shared-scope resources are deleted only when no unrelated VM uses them.
    if not doc['other_tagged_vms']:
        _delete_if_exists(doc['firewalls'], ['compute', 'firewall-rules', 'delete'], ['--quiet'])
    else:
        print('  CONSERVÉ : firewall HA, car un autre serveur porte encore son tag.')
    if doc['router'] and not doc['other_private_vms']:
        for name in doc['nat_names']:
            _delete(['compute', 'routers', 'nats', 'delete', name,
                     '--router=autokom-ha-router', f'--region={REGION}', '--quiet'], name)
        if not doc['router_shared']:
            _delete(['compute', 'routers', 'delete', 'autokom-ha-router',
                     f'--region={REGION}', '--quiet'], 'autokom-ha-router')
        else:
            print('  CONSERVÉ : Cloud Router partagé ; seul le NAT AUTOKOM HA a été retiré.')
    elif doc['router']:
        print('  CONSERVÉ : Cloud NAT/Router, car une autre VM privée peut en dépendre.')
    # Templates and service account have no running-compute cost. Keep them so
    # Terraform can recreate the MIG later without losing its identity/IAM setup.
    if doc['templates']:
        print('  CONSERVÉ : templates d’instances HA (aucune VM active ne leur est attachée).')
    if doc['service_account']:
        print('  CONSERVÉ : compte de service HA et ses droits IAM pour la réactivation.')

    # Final invariants: no regional workers/autoscaler remain and the primary VM is untouched.
    mig_after = _gcloud(['compute', 'instance-groups', 'managed', 'describe', MIG,
                         f'--region={REGION}', '--format=json'],
                        missing_ok=True, json_output=True)
    autoscaler_after = _gcloud(['compute', 'autoscalers', 'describe', AUTOSCALER,
                                f'--region={REGION}', '--format=json'],
                               missing_ok=True, json_output=True)
    remaining_workers = [row for row in _list('compute', 'instances', 'list')
                         if WORKER_RE.fullmatch(_name(row)) and _zone(row).startswith(REGION + '-')]
    if mig_after or autoscaler_after or remaining_workers:
        raise TeardownError('Des ressources de calcul HA subsistent : vérifier MIG, autoscaler et VM autokom-ha-web-*.')
    final = _gcloud(['compute', 'instances', 'describe', PRIMARY,
                     f'--zone={PRIMARY_ZONE}', '--format=json'], json_output=True)
    if final.get('status') != 'RUNNING' or _external_ip(final) != doc['primary']['ip']:
        raise TeardownError('Contrôle final du serveur principal non conforme : vérifier immédiatement.')
    print('\nAUTOKOM HA : ressources de calcul supprimées.')
    print('  Serveur principal : préservé et toujours RUNNING.')
    print('  DNS et certificats locaux : inchangés.')
    print('  Terraform, Ansible, code HA, templates, compte de service, bucket GCS et Artifact Registry : conservés.')
    print('  État Terraform : ressources GCP HA supprimées hors Terraform ; un futur plan les recréera si HA est réactivée.')
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(run(apply='--apply' in sys.argv,
                             domains_on_main='--domains-on-main' in sys.argv))
    except (RuntimeError, OSError, ValueError) as exc:
        print('AUTOKOM_HA_TEARDOWN_ERROR ' + str(exc), file=sys.stderr)
        raise SystemExit(2)
