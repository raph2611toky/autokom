#!/usr/bin/env python3
"""Réconciliation runtime en temps réel.

But général : corriger les incohérences de la stack déployée (Prometheus,
Grafana, datasource, Nginx, Alloy) directement sur les fichiers runtime, puis
recharger les services — sans réinstaller.

Action courante : neutraliser toute marque visible « AUTOKOM » et la remplacer
par une marque générique et aléatoire, stable entre deux exécutions.

Deux portées :
  • par défaut           : affichage seul (titres de dashboards, panneaux,
                           nom de datasource, realm Nginx). Les requêtes, UID et
                           labels ne bougent pas → aucune rupture.
  • --deep               : renomme aussi les cibles Prometheus (job_name
                           autokom-*) et le label Loki platform="autokom" de
                           manière cohérente partout (prometheus.yml, dashboards,
                           config Alloy). Les séries/journaux déjà ingérés sous
                           l'ancien label restent sous l'ancien nom (coupure
                           d'historique assumée).

Simulation par défaut (--check). --apply écrit (avec sauvegarde .bak), valide et
recharge. Idempotent : relançable à volonté.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import shutil
import subprocess
import time
from pathlib import Path

try:
    from cli_colors import pretty_print as _emit
except Exception:  # pragma: no cover - colors are optional
    def _emit(*args, **kwargs):
        print(*args, **kwargs)


class FixRuntimeError(RuntimeError):
    pass


# --- Emplacements runtime (tels que déployés par l'installeur) ----------------
PROM_CONFIG = Path('/etc/prometheus/prometheus.yml')
GRAFANA_DASH_DIR = Path('/var/lib/grafana/dashboards/autokom')
GRAFANA_DS = Path('/etc/grafana/provisioning/datasources/autokom-prometheus.yaml')
NGINX_DIRS = (Path('/etc/nginx/sites-available'), Path('/etc/nginx/snippets'),
              Path('/etc/nginx/conf.d'))
ALLOY_CANDIDATES = (Path('/etc/alloy/config.alloy'),
                    Path('/var/lib/autokom/logging/native/config.alloy'),
                    Path('/opt/autokom/logging/config.alloy'))
BRAND_STATE = Path('/etc/autokom/state/branding.json')

# Mots neutres : une marque « générale » qui ne révèle pas l'outil.
_POOL = ('platform', 'observ', 'telemetry', 'metrics', 'insight', 'nexus',
         'sentinel', 'beacon', 'pulse', 'vantage', 'horizon', 'summit')
_WORD = re.compile(r'autokom', re.IGNORECASE)
_MARKER_TAG = 'autokom-managed'   # repère interne : jamais renommé


# --- Marque -------------------------------------------------------------------
def _new_brand():
    word = secrets.choice(_POOL)
    suffix = secrets.token_hex(2)            # 4 hexa → aléatoire, unique
    return {'display': word.capitalize(), 'slug': f'{word}-{suffix}'}


def load_brand(apply_mode, override=None, regenerate=False):
    """Charge la marque persistée, ou en fabrique une (persistée au --apply)."""
    if override:
        if not re.fullmatch(r'[A-Za-z][\w -]{0,38}', override):
            raise FixRuntimeError('Marque invalide : lettres, chiffres, espace, "-" et "_" seulement')
        slug = re.sub(r'[^a-z0-9-]+', '-', override.lower()).strip('-') or 'brand'
        brand = {'display': override.strip(), 'slug': slug}
    elif BRAND_STATE.is_file() and not regenerate:
        try:
            data = json.loads(BRAND_STATE.read_text())
            brand = {'display': str(data['display']), 'slug': str(data['slug'])}
        except (ValueError, KeyError, OSError) as exc:
            raise FixRuntimeError(f'État de marque illisible : {BRAND_STATE}') from exc
    else:
        brand = _new_brand()
    if apply_mode and (override or regenerate or not BRAND_STATE.is_file()):
        BRAND_STATE.parent.mkdir(parents=True, exist_ok=True)
        tmp = BRAND_STATE.with_suffix('.tmp')
        tmp.write_text(json.dumps(brand, ensure_ascii=False, indent=2) + '\n')
        os.replace(tmp, BRAND_STATE)
    return brand


# --- Utilitaires d'écriture ---------------------------------------------------
class Change:
    __slots__ = ('path', 'detail')

    def __init__(self, path, detail):
        self.path = path
        self.detail = detail


def _backup(path):
    stamp = time.strftime('%Y%m%d-%H%M%S')
    shutil.copy2(path, path.with_name(path.name + f'.bak-fixruntime-{stamp}'))


def _display(text, brand):
    """Remplace le mot « autokom » (toute casse) par la marque d'affichage."""
    return _WORD.sub(brand['display'], text)


# --- Dashboards Grafana (affichage) ------------------------------------------
def _walk_display(node, brand, flagged):
    """Réécrit title/description (et tags non-repère) sur place ; renvoie n modifs."""
    count = 0
    if isinstance(node, dict):
        for key, value in node.items():
            if key in ('title', 'description') and isinstance(value, str) and _WORD.search(value):
                new = _display(value, brand)
                if new != value:
                    node[key] = new
                    count += 1
                    flagged.append(f'{key}: “{value}” → “{new}”')
            elif key == 'tags' and isinstance(value, list):
                for i, tag in enumerate(value):
                    if isinstance(tag, str) and tag != _MARKER_TAG and _WORD.search(tag):
                        value[i] = _WORD.sub(brand['slug'].split('-')[0], tag)
                        count += 1
            else:
                count += _walk_display(value, brand, flagged)
    elif isinstance(node, list):
        for item in node:
            count += _walk_display(item, brand, flagged)
    return count


def _job_map(prom_text, brand):
    """Jobs Prometheus autokom-* → marque (ex. autokom-loki → nexus-1a2b-loki)."""
    mapping = {}
    for job in re.findall(r'job_name:\s*[\'"]?(autokom-[\w-]+)', prom_text):
        mapping[job] = brand['slug'] + job[len('autokom'):]
    return mapping


def _apply_jobs(text, job_map):
    for old, new in job_map.items():
        text = re.sub(r'\b' + re.escape(old) + r'\b', new, text)
    return text


def _apply_platform(text, brand):
    """Remplace la valeur du label platform ("autokom" ou \\"autokom\\")."""
    return re.sub(r'(platform\s*=\s*\\?")autokom(\\?")',
                  r'\g<1>' + brand['slug'] + r'\g<2>', text)


def _walk_expr(node, job_map, brand):
    """Mode --deep : réaligne SEULEMENT les requêtes (jamais datasource.uid)."""
    count = 0
    if isinstance(node, dict):
        for key, value in node.items():
            if key in ('expr', 'query', 'rawSql', 'legendFormat') and isinstance(value, str):
                new = _apply_platform(_apply_jobs(value, job_map), brand)
                if new != value:
                    node[key] = new
                    count += 1
            else:
                count += _walk_expr(value, job_map, brand)
    elif isinstance(node, list):
        for item in node:
            count += _walk_expr(item, job_map, brand)
    return count


def plan_dashboards(brand, deep, prom_text, alloy_texts):
    changes = []
    if not GRAFANA_DASH_DIR.is_dir():
        return changes
    job_map = _job_map(prom_text, brand) if deep else {}
    for path in sorted(GRAFANA_DASH_DIR.glob('*.json')):
        try:
            data = json.loads(path.read_text())
        except (ValueError, OSError):
            continue
        flagged = []
        n = _walk_display(data, brand, flagged)
        if deep:
            e = _walk_expr(data, job_map, brand)
            if e:
                n += e
                flagged.append('requêtes réalignées (job_name / label platform)')
        if n:
            serial = json.dumps(data, ensure_ascii=False, indent=2) + '\n'
            changes.append(Change(path, {'json': serial, 'notes': flagged}))
    return changes


# --- Realm Nginx (affichage de l'authentification) ---------------------------
def plan_nginx(brand):
    changes = []
    for folder in NGINX_DIRS:
        if not folder.is_dir():
            continue
        for path in sorted(folder.rglob('*')):
            if not path.is_file() or '.bak-fixruntime-' in path.name or path.name.endswith('.tmp-fixruntime'):
                continue
            try:
                text = path.read_text()
            except (OSError, UnicodeDecodeError):
                continue
            if 'auth_basic' not in text or not _WORD.search(text):
                continue
            new = re.sub(r'(auth_basic\s+")[^"]*autokom[^"]*(")',
                         lambda m: m.group(1) + f'{brand["display"]} Metrics' + m.group(2),
                         text, flags=re.IGNORECASE)
            if new != text:
                changes.append(Change(path, {'text': new, 'notes': ['realm auth_basic']}))
    return changes


# --- Prometheus (cibles, mode --deep) ----------------------------------------
def plan_prometheus(brand, deep, prom_text, alloy_texts):
    if not deep or not PROM_CONFIG.is_file():
        return []
    job_map = _job_map(prom_text, brand)
    if not job_map:
        return []
    new = _apply_jobs(prom_text, job_map)
    if new == prom_text:
        return []
    notes = [f'{old} → {new_job}' for old, new_job in job_map.items()]
    return [Change(PROM_CONFIG, {'text': new, 'notes': notes})]


def plan_alloy(brand, deep, alloy_targets):
    if not deep:
        return []
    changes = []
    for path, text in alloy_targets:
        if not re.search(r'platform\s*=\s*"autokom"', text):
            continue
        new = re.sub(r'(platform\s*=\s*")autokom(")', r'\g<1>' + brand['slug'] + r'\g<2>', text)
        if new != text:
            changes.append(Change(path, {'text': new, 'notes': [f'label platform → {brand["slug"]}']}))
    return changes


# --- Validation + rechargement -----------------------------------------------
def _run(cmd):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=120).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _grafana_healthy(timeout=25):
    import urllib.request
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen('http://127.0.0.1:3000/api/health', timeout=3) as r:
                if r.status == 200:
                    return True
        except Exception:
            pass
        time.sleep(1.5)
    return False


def validate_and_reload(touched, deep):
    if PROM_CONFIG in touched and shutil.which('promtool'):
        if not _run(['promtool', 'check', 'config', str(PROM_CONFIG)]):
            raise FixRuntimeError('promtool a rejeté le nouveau prometheus.yml — restaurez le .bak')
    systemctl = shutil.which('systemctl')
    if not systemctl:
        _emit('  ! systemctl absent : rechargez Prometheus/Grafana manuellement')
        return
    if PROM_CONFIG in touched:
        if _run([systemctl, 'reload-or-restart', 'prometheus']):
            _emit('  + Prometheus rechargé')
        else:
            _emit('  ✗ Échec du rechargement Prometheus — vérifier journalctl -u prometheus')
    if deep and any(p.suffix == '.alloy' for p in touched):
        if shutil.which('alloy'):
            for p in touched:
                if p.suffix == '.alloy' and not _run(['alloy', 'validate', str(p)]):
                    raise FixRuntimeError(f'alloy validate a rejeté {p} — restaurez le .bak')
        _emit('  + Alloy rechargé' if _run([systemctl, 'restart', 'alloy'])
              else '  ✗ Échec du redémarrage Alloy — vérifier journalctl -u alloy')
    if any(GRAFANA_DASH_DIR in p.parents for p in touched):
        # restart puis contrôle réel de santé : on ne déclare pas « OK » à l'aveugle.
        _run([systemctl, 'restart', 'grafana-server'])
        if _grafana_healthy():
            _emit('  + Grafana redémarré (health 200)')
        else:
            raise FixRuntimeError('Grafana ne répond pas après redémarrage — '
                                  'voir journalctl -u grafana-server ; restaurez les .bak si besoin')
    if any(str(p).startswith('/etc/nginx') for p in touched):
        _emit('  + Nginx rechargé' if _run([systemctl, 'reload', 'nginx'])
              else '  ✗ Échec du rechargement Nginx — vérifier nginx -t')


# --- Orchestration ------------------------------------------------------------
def _write(change):
    _backup(change.path)
    payload = change.detail.get('json') or change.detail.get('text')
    tmp = change.path.with_name(change.path.name + '.tmp-fixruntime')
    tmp.write_text(payload)
    shutil.copymode(change.path, tmp)
    os.replace(tmp, change.path)


def run(argv):
    parser = argparse.ArgumentParser(
        prog='autokom fix-runtime',
        description='Réconcilier le runtime et neutraliser l’affichage AUTOKOM')
    group = parser.add_mutually_exclusive_group()
    group.add_argument('--check', action='store_true', help='Simulation (défaut) : liste les changements sans écrire')
    group.add_argument('--apply', action='store_true', help='Appliquer (sauvegarde .bak, validation, rechargement)')
    parser.add_argument('--deep', action='store_true',
                        help='Renommer aussi les cibles Prometheus et le label Loki (cohérent partout)')
    parser.add_argument('--brand', help='Imposer la marque (sinon mot neutre + suffixe aléatoire, persisté)')
    parser.add_argument('--regenerate', action='store_true', help='Tirer une nouvelle marque aléatoire')
    args = parser.parse_args(argv)
    apply_mode = args.apply

    if apply_mode and os.geteuid() != 0:
        raise FixRuntimeError('Utiliser sudo autokom fix-runtime --apply')

    brand = load_brand(apply_mode, override=args.brand, regenerate=args.regenerate)

    prom_text = PROM_CONFIG.read_text() if PROM_CONFIG.is_file() else ''
    alloy_targets = [(p, p.read_text()) for p in ALLOY_CANDIDATES
                     if p.is_file() and _read_safe(p)]
    alloy_texts = [t for _, t in alloy_targets]

    changes = []
    changes += plan_dashboards(brand, args.deep, prom_text, alloy_texts)
    changes += plan_nginx(brand)
    changes += plan_prometheus(brand, args.deep, prom_text, alloy_texts)
    changes += plan_alloy(brand, args.deep, alloy_targets)
    # NOTE : le nom de la datasource Grafana est un IDENTIFIANT (Grafana apparie
    # les datasources provisionnées par nom). Le renommer en gardant l'uid fait
    # planter Grafana (« data source with the same uid already exists »). On n'y
    # touche donc jamais ici : ça relève du rebrand source + re-provision.

    _emit(f'\n◈ Réconciliation runtime — marque « {brand["display"]} » (slug {brand["slug"]})')
    _emit(f'  Portée : {"profonde (cibles + labels)" if args.deep else "affichage seul"}'
          f' · Mode : {"APPLICATION" if apply_mode else "SIMULATION"}\n')

    if not changes:
        _emit('  ✓ Runtime déjà cohérent : aucun affichage AUTOKOM détecté.')
        return 0

    for change in changes:
        _emit(f'  › {change.path}')
        for note in change.detail.get('notes', [])[:6]:
            _emit(f'      - {note}')

    if not apply_mode:
        _emit(f'\n  ! {len(changes)} fichier(s) à modifier. Relancer avec --apply'
              + (' --deep' if args.deep else '') + ' pour écrire et recharger.')
        return 0

    touched = []
    for change in changes:
        _write(change)
        touched.append(change.path)
    _emit(f'\n  ✓ {len(touched)} fichier(s) réécrits (sauvegardes .bak-fixruntime-*).')
    validate_and_reload(touched, args.deep)
    _emit(f'  ✓ Runtime réaligné sur « {brand["display"]} ».')
    if args.deep:
        _emit('  › Note : séries/journaux déjà ingérés sous l’ancien label restent sous l’ancien nom.')
    return 0


def _read_safe(path):
    try:
        path.read_text()
        return True
    except (OSError, UnicodeDecodeError):
        return False


def main(argv=None):
    return run(list(argv) if argv is not None else [])


if __name__ == '__main__':
    import sys
    try:
        raise SystemExit(main(sys.argv[1:]))
    except FixRuntimeError as exc:
        _emit(f'  ✗ {exc}')
        raise SystemExit(1)
