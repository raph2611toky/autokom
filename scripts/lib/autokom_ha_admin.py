#!/usr/bin/env python3
"""AUTOKOM iac ha : read-only inventory and controlled observability provisioning."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import urllib.parse
import urllib.request

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'scripts/ha'))
import autokom_ha_preflight as pf
import autokom_ha_extra as extra
import autokom_ha_observability as observe
from autokom_ha_feature import (is_enabled as ha_feature_enabled,
                                set_enabled as set_ha_feature_enabled,
                                suspend_units as suspend_ha_units,
                                unit_states as ha_unit_states, HAFeatureError)

class HaError(RuntimeError):
    pass

def _use_gce_identity() -> None:
    if os.environ.get('AUTOKOM_GCP_AUTH_MODE') == 'metadata':
        return
    request = urllib.request.Request('http://169.254.169.254/computeMetadata/v1/instance/id',
                                     headers={'Metadata-Flavor': 'Google'})
    try:
        with urllib.request.urlopen(request, timeout=1.2) as response:
            if response.headers.get('Metadata-Flavor') == 'Google':
                os.environ['AUTOKOM_GCP_AUTH_MODE'] = 'metadata'
    except (OSError, TimeoutError):
        pass  # Kali workstation can use gcloud credentials.

def _report(*, metrics: bool = False, details: bool = True) -> dict:
    _use_gce_identity()
    report = pf.inventory(pf.DEFAULT_PROJECT, pf.DEFAULT_REGION,
                          pf.DEFAULT_MIG, pf.DEFAULT_LB_BACKEND,
                          pf.DEFAULT_LB_MAP, pf.DEFAULT_FORWARD_RULE, metrics)
    if details:
        report = extra.enrich(report, cpu_and_network=metrics)
        from autokom_ha_apps import _read_delivery
        import time
        delivery, _ = _read_delivery()
        timestamp = (delivery or {}).get('updated')
        if (type(timestamp) is int and 0 <= time.time() - timestamp <= 330
                and delivery.get('public_routing_verified') is True
                and any(row.get('status') == 'PUBLIC_HTTPS_ACTIVE' and row.get('ha') is True
                        for row in delivery['applications'] if isinstance(row, dict))):
            report['issues'] = [issue for issue in report['issues'] if not issue.startswith('Delivery GCP')]
            report['can_host_customer_applications'] = not report['issues']
    return report

def _n(value, width=16):
    if value is None:
        return '-'.ljust(width)
    return str(value)[:width].ljust(width)

def cmd_list(args):
    report = _report(metrics=not args.fast)
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return 0
    print(f'AUTOKOM HA · MIG {report["mig"]} · IP publique du LB {report.get("forwarding_ip") or "-"}')
    print('INSTANCE             ZONE           IP PRIVÉE       ETAT     SANTÉ      ACTION       CPU    ENTRANT  SORTANT')
    for row in report['instances']:
        cpu = f'{100*row["cpu_utilization"]:.1f}%' if 'cpu_utilization' in row else '-'
        recv = f'{row["network_receive_Bps"] / 1024:.1f}kB/s' if 'network_receive_Bps' in row else '-'
        sent = f'{row["network_send_Bps"] / 1024:.1f}kB/s' if 'network_send_Bps' in row else '-'
        print(f'{_n(row["name"],20)} {_n(row["zone"],14)} {_n(row.get("private_ip"),15)} '
              f'{_n(row["status"],8)} {_n(row.get("health"),10)} {_n(row.get("action"),12)} '
              f'{_n(cpu,6)} {_n(recv,8)} {sent}')
    print(f'Load Balancer : healthy={report["healthy_backends"]} ; mode={report["bootstrap_mode"]}')
    if 'lb_requests_5m' in report:
        print('Requêtes LB (5 min) : ' + ', '.join(f'{key}={value}' for key, value in report['lb_requests_5m'].items()))
    print('HA applicative : ' + ('active' if report['can_host_customer_applications'] else 'NON ACTIVE'))
    if not args.fast:
        for issue in report['issues']:
            print('BLOQUANT : ' + issue)
    return 0

def cmd_logs(args):
    if args.source == 'publisher':
        return _journal('autokom-ha-autopublish.service', args.lines)
    if args.source == 'delivery':
        return _journal('autokom-ha-delivery.service', args.lines)
    if args.source == 'exporter':
        return _journal('autokom-ha-metrics.service', args.lines)
    report = _report(details=False)
    candidates = {node['name']: node['zone'] for node in report['instances']}
    if not args.instance:
        print('Workers dans le MIG : ' + ', '.join(candidates))
        print('Choisir --instance NOM, ou --source publisher/exporter')
        return 0
    if args.instance not in candidates:
        raise HaError('Nom absent du MIG actuel : lecture refusée')
    print(f'Console série de {args.instance} ({candidates[args.instance]}) :')
    print(extra.serial_log(report['project'], candidates[args.instance], args.instance, args.lines))
    return 0

def _journal(service, lines):
    result = subprocess.run(['journalctl', '-u', service, '-n', str(lines), '--no-pager', '--output=short-iso'],
                            capture_output=True, text=True, timeout=20, check=False)
    if result.returncode:
        raise HaError('Journaux systemd indisponibles : ' + service)
    print(result.stdout)
    return 0

def _get_json(url):
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(url, timeout=5) as resp:
        return json.load(resp)


def prom_query(expr):
    from observability_config import load
    cfg = load()
    uri = cfg.prometheus_base + '/api/v1/query?' + urllib.parse.urlencode({'query': expr})
    doc = _get_json(uri)
    if doc.get('status') != 'success':
        raise HaError('Requête Prometheus non valide')
    return doc.get('data', {}).get('result', [])

def _prom_targets():
    from observability_config import load
    cfg = load()
    obj = _get_json(cfg.prometheus_base + '/api/v1/targets?state=active')
    for target in obj.get('data', {}).get('activeTargets', []):
        if target.get('labels', {}).get('job') == 'autokom-gcp-ha':
            return {'health': target.get('health', 'unknown'), 'error': target.get('lastError', ''),
                    'last_scrape': target.get('lastScrape', '')}
    return {'health': 'absent', 'error': 'Scrape AUTOKOM HA not installed'}

def cmd_monitor(args):
    if not ha_feature_enabled():
        if args.apply:
            raise HaError('HA temporairement suspendue : réactivez-la seulement après restauration des ressources GCP.')
        print('AUTOKOM HA suspendue : aucun provisionnement de monitoring HA.')
        return 0
    from observability_config import load
    cfg = load()
    if args.apply or args.check:
        observe.install(apply=args.apply, datasource_uid=cfg.datasource_uid)
        if args.check:
            return 0
    print('Prometheus : ' + cfg.prometheus_base)
    print('Grafana : ' + cfg.grafana_base)
    print('Dashboard HA : /d/autokom-gcp-ha-20261110')
    try:
        target = _prom_targets()
        print('Cible autokom-gcp-ha : ' + target['health'])
        if target.get('error'):
            print('Scrape : ' + str(target['error'])[:180])
        for expr in ('autokom_ha_mig_instances','autokom_ha_lb_healthy_backends',
                     'autokom_ha_readiness_ok','autokom_ha_metrics_scrape_success'):
            results = prom_query(expr)
            if results:
                print(expr + ' : ' + str(results[0].get('value', [None, 'absent'])[-1]))
            else:
                print(expr + ' : absent (pas zéro)')
    except (OSError, ValueError, RuntimeError, HaError) as exc:
        print('Monitoring non vérifiable : ' + type(exc).__name__)
        return 2
    return 0

def cmd_doctor(args):
    if not ha_feature_enabled():
        print('AUTOKOM HA suspendue : diagnostic GCP non exécuté ; le mode serveur principal est actif.')
        return 0
    report = _report(metrics=True)
    critical = 0
    print('AUTOKOM HA · diagnostic')
    print('  MIG : ' + report['mig'])
    print('  Workers : ' + str(report['instance_count']))
    print('  Backends sains : ' + str(report['healthy_backends']))
    print('  Endpoint public : ' + str(report['forwarding_ip']))
    for issue in report['issues']:
        print('  BLOQUANT : ' + issue)
        critical += 1
    print('  Applications GCP : vérifier les rapports de réconciliation et les health checks par release')
    print('  Publication automatique : ' + ('timer présent' if _systemd_enabled('autokom-ha-autopublish.timer') else 'timer absent'))
    if not _systemd_enabled('autokom-ha-autopublish.timer'):
        critical += 1
    folder = Path('/var/lib/autokom/ha/publish-queue')
    if folder.is_dir():
        print('  Images en file de publication : ' + str(len(list(folder.glob('*.json')))))
    try:
        target = _prom_targets()
        print('  Prometheus HA : ' + target['health'])
        if target['health'] != 'up':
            critical += 1
    except (OSError, ValueError, RuntimeError):
        print('  Prometheus HA : indisponible')
        critical += 1
    delivery = Path('/var/lib/autokom/ha/delivery-status.json')
    if delivery.is_file() and not delivery.is_symlink():
        try:
            doc = json.loads(delivery.read_text(encoding='utf-8'))
            for app in doc.get('applications', [])[:50]:
                print('  Application ' + str(app.get('environment')) + ' : ' + str(app.get('status')) +
                      ' / répliques saines=' + str(app.get('healthy_replicas', 0)) +
                      ' / HA demandée=' + str(app.get('ha', False)))
        except (OSError, ValueError, TypeError):
            print('  Contrôleur livraison : rapport illisible')
    print('  Haute disponibilité client : ' + ('confirmée' if report['can_host_customer_applications'] else 'NON VALIDÉE'))
    print('  STATUT GLOBAL : ' + ('BLOQUÉ' if critical else 'à vérifier au niveau applicatif'))
    return 2 if critical else 0

def cmd_delivery(args):
<<<<<<< HEAD
    """Explicit installation / read-only status of cloud HTTP staging controller."""
    if not ha_feature_enabled() and not args.status:
        if args.apply:
            raise HaError('HA temporairement suspendue : contrôleur cloud non activable.')
        print('AUTOKOM HA suspendue : prévol cloud ignoré, aucune requête GCP exécutée.')
        return 0
    if args.status and not ha_feature_enabled():
        print('AUTOKOM HA suspendue : rapport de livraison historique conservé, aucun contrôleur actif.')
        return 0
=======
    """Explicit installation / read-only status of the GCP delivery timer."""
>>>>>>> e16d9bbdaf32b9e56ec9779d7da5cf29ce2c0b01
    if args.status:
        file = Path('/var/lib/autokom/ha/delivery-status.json')
        if file.is_symlink() or not file.is_file():
            print('AUTOKOM HA delivery: aucun rapport (service non démarré ou aucune exécution).')
            return 3
        try:
            report = json.loads(file.read_text(encoding='utf-8'))
        except (OSError, ValueError) as exc:
            raise HaError('Rapport de livraison illisible') from exc
        for app in report.get('applications', []):
            print(str(app.get('environment')) + ' · ' + str(app.get('status')) +
                  ' · replicas=' + str(app.get('healthy_replicas', 'indisponible')) +
                  ' · HA=' + str(app.get('ha')))
            for host, status in (app.get('https_by_host') or {}).items():
                print('  ' + str(host) + ' · ' + str(status))
        for host, status in (report.get('dns_fallback') or {}).items():
            print('Retour DNS : ' + str(host) + ' · ' + str(status))
        capacity = report.get('capacity') if isinstance(report.get('capacity'), dict) else {}
        if capacity:
            print('Capacite du MIG : besoin=' + str(capacity.get('required')) +
                  ' · minimum demande=' + str(capacity.get('target')) +
                  ' · etat=' + str(capacity.get('status')))
        if report.get('cleanup_error'):
            print('ATTENTION : nettoyage des anciennes routes LB a reessayer')
        if report.get('capacity_error'):
            print('ATTENTION : demande de capacite GCP refusee; voir IAM/autoscaler')
        print('HTTPS public vérifié : ' + ('oui pour au moins une application HA' if report.get('cloud_https_ready') is True else 'non'))
        return 0
    _use_gce_identity()
    report = _report(details=False)
    if (report['bootstrap_mode'] != 'delivery_worker' or report['instance_count'] < 2 or
            report['healthy_backends'] < 2):
        raise HaError('Workers GCP delivery non prêts : vérifier le nouveau template et les contrôles de santé.')
    sys.path.insert(0, str(ROOT / 'scripts/ha'))
    from autokom_ha_delivery import reconcile, BUCKET
    from autokom_ha_registry import metadata_token
    req = urllib.request.Request('https://storage.googleapis.com/storage/v1/b/' + BUCKET,
                                 headers={'Authorization': 'Bearer ' + metadata_token()})
    try:
        with urllib.request.urlopen(req, timeout=12) as response:
            if response.status != 200:
                raise HaError('GCS state bucket unreachable')
    except urllib.error.HTTPError as exc:
        raise HaError('GCS state bucket HTTP_' + str(exc.code)) from None
    print('GCS état privé et deux workers delivery : vérifiés')
    if args.check:
        doc = reconcile(dry_run=True)
        print(json.dumps(doc, ensure_ascii=False, indent=2))
        print('Simulation : aucun conteneur, NEG ou domaine modifié.')
        return 0
    if os.geteuid() != 0:
        raise HaError('Activation du contrôleur : root requis')
    units = ('autokom-ha-delivery.service', 'autokom-ha-delivery.timer')
    for unit in units:
        source = ROOT / 'scripts/ha/systemd' / unit
        dest = Path('/etc/systemd/system') / unit
        if not source.is_file() or source.is_symlink():
            raise HaError('Unité systemd source manquante')
        if dest.exists() and dest.is_symlink():
            raise HaError('Unité systemd déjà redirigée : refus')
        import shutil
        shutil.copy2(source, dest)
        os.chmod(dest, 0o644)
    def checked(*argv):
        value = subprocess.run(argv, capture_output=True, text=True, timeout=30)
        if value.returncode:
            raise HaError('Commande systemd échouée : ' + argv[-1])
    checked('systemctl', 'daemon-reload')
    checked('systemctl', 'enable', '--now', 'autokom-ha-delivery.timer')
    checked('systemctl', 'start', '--no-block', 'autokom-ha-delivery.service')
    print('Service de reconciliation cloud activé (timer 90 s).')
    print('Bascule automatique réservée aux applications HA éligibles, avec TLS et réplicas vérifiés.')
    print('Etat : autokom iac ha delivery --status')
    return 0

def _systemd_enabled(unit):
    try:
        result = subprocess.run(['systemctl', 'is-enabled', '--quiet', unit], timeout=5,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return result.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False

def cmd_suspend(args):
    if args.check:
        print('AUTOKOM HA · suspension temporaire')
        print('  Fonction HA : ' + ('ACTIVE' if ha_feature_enabled() else 'DÉSACTIVÉE'))
        for row in ha_unit_states():
            print(f"  {row['unit']}: {row['active']} / {row['enabled']} ({row['load']})")
        print('  Les fichiers Terraform, Ansible, scripts, manifestes et images ne sont pas supprimés.')
        return 0
    if os.geteuid() != 0:
        raise HaError('Suspension HA : root requis (sudo autokom iac ha suspend --apply).')
    set_ha_feature_enabled(False)
    changed = suspend_ha_units()
    print('AUTOKOM HA : suspendue temporairement.')
    print('  AUTOKOM_HA_ENABLED=false · services et timers HA arrêtés.')
    for item in changed:
        print('  - ' + item)
    print('  Code, configurations Terraform/Ansible, files locales, manifestes GCS et images conservés.')
    return 0


def cmd_teardown(args):
    if os.geteuid() != 0 and args.apply:
        raise HaError('Nettoyage GCP HA : root requis.')
    if args.apply and not args.domains_on_main:
        raise HaError('Avant suppression du Load Balancer, confirmez que les domaines applicatifs pointent déjà vers le serveur principal avec --domains-on-main.')
    from autokom_ha_teardown import run as teardown_run
    return teardown_run(apply=args.apply, domains_on_main=args.domains_on_main)


def cmd_rights(args):
    """Root-only read-only Django entitlement inspection; no entitlement mutation."""
    if os.geteuid() != 0:
        raise HaError('Les droits des projets nécessitent : sudo autokom iac ha rights --list')
    from autokom_app_manager import run_as_service, VENV
    cmd = [str(VENV/'bin/python'), 'manage.py', 'autokom_ha_rights']
    if args.environment:
        cmd += ['--environment', args.environment]
    elif args.project:
        cmd += ['--project', args.project]
    else:
        cmd += ['--list']
    run_as_service(cmd, timeout=40)
    return 0

# Extension additive, aucune modification des chemins existants de livraison/CI.
def cmd_apps(args):
    """Inventaire par worker, état désiré + santé endpoint GCP, sans mutation."""
    if not ha_feature_enabled():
        print('AUTOKOM HA suspendue : aucun inventaire de workers GCP ; les applications utilisent le serveur principal.')
        return 0
    from autokom_ha_apps import get_inventory, output
    # L'inventaire brut pf.inventory() n'a ni IP ni sante par VM.
    # extra.enrich() effectue les lectures GCP manquantes, comme `ha list`.
    report = _report(metrics=False, details=True)
    data = get_inventory(report)
    if args.diagnose and not args.worker:
        from autokom_ha_apps import diagnostic_local_releases
        data['local_releases'] = diagnostic_local_releases(data)
    if args.worker:
        nodes = [w for w in data['workers'] if w['name'] == args.worker]
        if not nodes:
            raise HaError('Worker absent du MIG actuel : ' + args.worker[:64])
        selected = {a['environment'] for a in nodes[0]['applications']}
        data['workers'] = nodes
        data['applications'] = [a for a in data['applications'] if a['environment'] in selected]
        data['unassigned'] = []
    return output(data, ha_only=args.ha_only, as_json=(args.json or args.output == 'json'),
                  diagnose=args.diagnose, wide=args.output == 'wide')

def main(argv=None):
    p = argparse.ArgumentParser(prog='autokom iac ha', description='MIG, LB, logs, supervision et diagnostic HA')
    commands = p.add_subparsers(dest='action', required=True)
    a = commands.add_parser('list', help='VM, IP, état, actions, CPU, réseau, LB')
    a.add_argument('--json', action='store_true')
    a.add_argument('--fast', action='store_true', help='Sans requêtes de métriques Cloud Monitoring')
    b = commands.add_parser('logs', help='Logs série worker ou systemd exporter/publisher')
    b.add_argument('--instance', default=None)
    b.add_argument('--source', choices=('worker','publisher','exporter','delivery'), default='worker')
    b.add_argument('--lines', type=int, default=80)
    c = commands.add_parser('monitor', help='Prometheus/Grafana, installation HA idempotente')
    group = c.add_mutually_exclusive_group()
    group.add_argument('--check', action='store_true', help='Simulation, sans changement')
    group.add_argument('--apply', action='store_true', help='Provisionner (root + passphrase)')
    commands.add_parser('doctor', help='Contrôles HA end-to-end, sans faux positifs')
    rights = commands.add_parser('rights', help='Plans et options HA réellement accordés (sudo, lecture seule)')
    select_rights = rights.add_mutually_exclusive_group()
    select_rights.add_argument('--environment', default=None, help='UUID environnement')
    select_rights.add_argument('--project', default=None, help='UUID projet')
    select_rights.add_argument('--list', action='store_true', help='Derniers environnements')
    delivery = commands.add_parser('delivery', help='Agent cloud + routage GCP HTTP de préparation')
    mode = delivery.add_mutually_exclusive_group(required=True)
    mode.add_argument('--check', action='store_true', help='Prévol sans modification')
    mode.add_argument('--apply', action='store_true', help='Activer le contrôleur systemd (root)')
    mode.add_argument('--status', action='store_true', help='Rapport de réconciliation et santé applicative')
    upgrade = commands.add_parser('upgrade', help='Mettre a niveau les workers MIG 2 vCPU / 4 Go / 70 Go')
    upgr_mode = upgrade.add_mutually_exclusive_group(required=True)
    upgr_mode.add_argument('--check', action='store_true', help='Plan Terraform sans changement')
    upgr_mode.add_argument('--apply', action='store_true', help='Upgrade progressif confirme')
    apps = commands.add_parser('apps', help='Applications par worker, répliques et statut HA (lecture seule)')
    apps.add_argument('--ha-only', action='store_true', help='Afficher uniquement les applications demandant la HA')
    apps.add_argument('--json', action='store_true', help='Inventaire JSON, sans secrets')
    apps.add_argument('-o', '--output', choices=('wide', 'json'), default='wide',
                      help='Format tabulaire large (défaut) ou JSON')
    apps.add_argument('--diagnose', action='store_true',
                      help='Analyser les publications locales exclues du delivery GCP (sudo)')
    apps.add_argument('--worker', default=None, help='Limiter la vue à un worker du MIG')
<<<<<<< HEAD
    suspend = commands.add_parser('suspend', help='Désactiver temporairement la HA sans supprimer ses configurations')
    suspend_mode = suspend.add_mutually_exclusive_group(required=True)
    suspend_mode.add_argument('--check', action='store_true', help='Afficher le mode et les services HA')
    suspend_mode.add_argument('--apply', action='store_true', help='Désactiver le mode HA et arrêter ses timers')
    teardown = commands.add_parser('teardown', help='Supprimer les ressources GCP HA, sans toucher au serveur principal')
    teardown_mode = teardown.add_mutually_exclusive_group(required=True)
    teardown_mode.add_argument('--check', action='store_true', help='Inventaire et plan de suppression, sans mutation')
    teardown_mode.add_argument('--apply', action='store_true', help='Supprimer les ressources HA après confirmation')
    teardown.add_argument('--domains-on-main', action='store_true',
                          help='Confirmer que les domaines applicatifs pointent déjà vers le serveur principal')
=======
    app = commands.add_parser('app', help='Trafic et journaux HTTP d’un domaine sur ses réplicas GCP')
    app.add_argument('hostname')
    app_commands = app.add_subparsers(dest='app_action', required=True)
    follow = app_commands.add_parser('follow', help='Répartition par worker en temps réel')
    follow.add_argument('--seconds', type=int, default=300, help='Durée maximale, de 1 à 900 secondes')
    follow.add_argument('--requests', action='store_true', help='Mode défilant avec une ligne par requête')
    follow.add_argument('--plain', action='store_true', help='Mode défilant sans séquences de terminal')
    follow.add_argument('--tag', help='Isoler un benchmark marqué akbench-…')
    access = app_commands.add_parser('logs', help='Historique des requêtes HTTP enregistrées par les workers')
    retained = access.add_mutually_exclusive_group()
    retained.add_argument('--lines', type=int, default=200, help='Nombre de lignes par worker, de 1 à 5000')
    retained.add_argument('--all', action='store_true', help='Journaux courants et rotations encore présentes')
    access.add_argument('--tag', help='Filtrer les lignes retenues par marqueur de benchmark')
>>>>>>> e16d9bbdaf32b9e56ec9779d7da5cf29ce2c0b01
    args = p.parse_args(argv)
    if args.action == 'list':
        return cmd_list(args)
    if args.action == 'logs':
        if not (1 <= args.lines <= 500):
            raise HaError('--lines : de 1 à 500')
        return cmd_logs(args)
    if args.action == 'monitor':
        return cmd_monitor(args)
    if args.action == 'doctor':
        return cmd_doctor(args)
    if args.action == 'rights':
        return cmd_rights(args)
    if args.action == 'delivery':
        return cmd_delivery(args)
    if args.action == 'upgrade':
        if not ha_feature_enabled():
            if args.apply:
                raise HaError('HA temporairement suspendue : mise à niveau des workers refusée.')
            print('AUTOKOM HA suspendue : aucune mise à niveau de workers.')
            return 0
        from autokom_ha_infra_upgrade import run as upgrade_run
        return upgrade_run(apply=args.apply)
    if args.action == 'apps':
        return cmd_apps(args)
<<<<<<< HEAD
    if args.action == 'suspend':
        return cmd_suspend(args)
    if args.action == 'teardown':
        return cmd_teardown(args)
=======
    if args.action == 'app':
        from autokom_ha_traffic import run
        return run(args)
>>>>>>> e16d9bbdaf32b9e56ec9779d7da5cf29ce2c0b01
    return 2

if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except (HaError, ValueError, OSError, RuntimeError) as exc:
        print('AUTOKOM_HA_ERROR ' + str(exc), file=sys.stderr)
        raise SystemExit(2)
