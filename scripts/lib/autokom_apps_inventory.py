#!/usr/bin/env python3
"""Read-only local customer application inventory (no GCP or database dependency)."""
from __future__ import annotations

import argparse
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import stat
import subprocess
import sys

ROOTS = {'production': Path('/var/lib/autokom/client-runtime'),
         'preproduction': Path('/var/lib/autokom-preprod/client-runtime')}
UUID = re.compile(r'[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}')
NAME = re.compile(r'autokom-[a-f0-9]{20}')
HOST = re.compile(r'(?=.{4,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}')
LB_IP = '35.186.239.102'

class InventoryError(RuntimeError):
    pass


def read_owned(path, limit=65536):
    # No symbolic links, untrusted owners, oversized files or secret env dumps.
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'r', encoding='utf-8') as fp:
        st = os.fstat(fp.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_uid != 0 or st.st_mode & 0o022 or st.st_size > limit:
            raise ValueError('unsafe state')
        result = fp.read(limit + 1)
        if len(result) > limit:
            raise ValueError('oversized state')
        return result


def safe_directory(path):
    st = path.lstat()
    return stat.S_ISDIR(st.st_mode) and st.st_uid == 0 and not st.st_mode & 0o022


def command(args, timeout=8):
    try:
        result = subprocess.run(args, capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout if result.returncode == 0 else None


def docker_inventory():
    raw = command(['docker', 'ps', '-a', '--format', '{{.Names}}'])
    if raw is None:
        raise InventoryError('Docker indisponible : inventaire non vérifiable.')
    result = {}
    for name in sorted(set(raw.splitlines())):
        if not NAME.fullmatch(name):
            continue
        # Do not retrieve .Config.Env or full inspect output.
        template = ('{{json .State.Status}}\t{{if .State.Health}}{{json .State.Health.Status}}{{else}}null{{end}}'
                    '\t{{json .NetworkSettings.Networks}}')
        value = command(['docker', 'container', 'inspect', '--format', template, name])
        try:
            status, health, networks = map(json.loads, value.strip().split('\t', 2))
            ips = []
            for network in (networks or {}).values():
                for key in ('IPAddress', 'GlobalIPv6Address'):
                    try: ips.append(str(ipaddress.ip_address(network.get(key, ''))))
                    except ValueError: pass
            result[name] = {'status': status if status in ('created','running','paused','restarting','removing','exited','dead') else 'unknown',
                            'health': health if health in ('healthy','unhealthy','starting') else None,
                            'docker_ips': sorted(set(ips))}
        except (AttributeError, ValueError, TypeError):
            result[name] = {'status': 'unknown', 'health': None, 'docker_ips': []}
    return result


def primary_ip():
    try:
        from autokom_env_manager import read_env
        path = Path('/etc/autokom/secrets/runtime.env')
        # Check ownership before using existing parser; no value except ingress is returned.
        st = path.lstat()
        if not stat.S_ISREG(st.st_mode) or st.st_uid != 0 or st.st_mode & 0o077:
            return None
        ip = ipaddress.IPv4Address(read_env(path).get('AUTOKOM_INGRESS_IPV4', ''))
        return str(ip) if ip.is_global else None
    except (OSError, ValueError, RuntimeError):
        return None


def dns_probe(host, origin):
    answers = []
    for resolver in ('1.1.1.1', '8.8.8.8'):
        ips = set()
        for kind in ('A', 'AAAA'):
            raw = command(['dig', '@'+resolver, '+time=2', '+tries=1', '+noall', '+comments', '+answer', host, kind], 4)
            if raw is None or 'status: NOERROR,' not in raw:
                return {'route': 'UNKNOWN', 'dns_ips': sorted(set().union(*answers, ips))}
            for line in raw.splitlines():
                fields = line.split()
                if len(fields) >= 5 and fields[-2] in ('A', 'AAAA'):
                    try: ips.add(str(ipaddress.ip_address(fields[-1])))
                    except ValueError: pass
        answers.append(ips)
    ips = sorted(set().union(*answers))
    if answers[0] != answers[1]: route = 'PROPAGATING'
    elif not ips: route = 'NO_ADDRESS'
    elif ips == [LB_IP]: route = 'GCP_LB'
    elif origin and ips == [origin]: route = 'MAIN'
    else: route = 'OTHER_OR_PROXY'
    return {'route': route, 'dns_ips': ips}


def https_probe(host, address='127.0.0.1'):
    raw = command(['curl', '--disable', '--noproxy', '*', '-sS', '--max-time', '6',
                   '--resolve', f'{host}:443:{address}', '-o', '/dev/null', '-w', '%{http_code}',
                   f'https://{host}/'], 8)
    return int(raw) if raw and re.fullmatch(r'[1-5][0-9]{2}', raw) else None


def collect(*, verify=False, roots=None):
    containers = docker_inventory()
    rows, warnings, referenced = [], [], set()
    origin = primary_ip()
    for profile, root in (ROOTS if roots is None else roots).items():
        if not root.exists() and not root.is_symlink():
            continue
        if not safe_directory(root):
            raise InventoryError('Répertoire runtime non conforme : ' + profile)
        owners = {}
        for path in sorted(root.glob('domain-owner-*.txt')):
            host = path.name[len('domain-owner-'):-4]
            try:
                env = read_owned(path, 128).strip()
                if not HOST.fullmatch(host) or not UUID.fullmatch(env): raise ValueError
                owners.setdefault(env, []).append(host)
            except (OSError, ValueError):
                warnings.append(profile + ': marqueur de domaine invalide')
        envs = set(owners) | {p.name for p in root.iterdir() if UUID.fullmatch(p.name) and os.path.lexists(p / 'current.json')}
        for env in sorted(envs):
            base = root / env
            current = base / 'current.json'
            state, name, release = {}, None, None
            try:
                if not safe_directory(base): raise ValueError
                state = json.loads(read_owned(current))
                if not isinstance(state, dict) or state.get('environment_id') != env: raise ValueError
                candidate, rid = state.get('name'), state.get('run_id')
                if not isinstance(candidate, str) or not NAME.fullmatch(candidate) or not isinstance(rid, str) or not UUID.fullmatch(rid): raise ValueError
                name, release = candidate, rid
                referenced.add(name)
            except (OSError, ValueError):
                state = {}
                warnings.append(profile + ': état actif absent/invalide pour ' + env)
            private = os.path.lexists(base / 'preview-access.json')
            pending = os.path.lexists(base / 'previous.json')
            info = containers.get(name, {'status': 'missing' if name else 'unknown', 'health': None, 'docker_ips': []})
            port = state.get('port')
            port = port if type(port) is int and 1 <= port <= 65535 else None
            for host in owners.get(env, [None]):
                row = {'domain': host, 'profile': profile, 'environment': env, 'release': release,
                       'container': name, **info, 'local_port': port, 'pending_release': pending,
                       'access': 'private' if private else 'public' if host else 'unassigned',
                       'route': 'PRIVATE' if private else 'NOT_CHECKED', 'dns_ips': [], 'local_https': None}
                if verify and host and not private:
                    row.update(dns_probe(host, origin))
                    row['local_https'] = https_probe(host)
                rows.append(row)
    # Report residual containers, not as published applications.
    for name in sorted(set(containers) - referenced):
        rows.append({'domain': None, 'profile': 'untracked', 'environment': None, 'release': None,
                     'container': name, **containers[name], 'local_port': None, 'pending_release': False,
                     'access': 'unknown', 'route': 'UNTRACKED', 'dns_ips': [], 'local_https': None})
    rows.sort(key=lambda r: (r['profile'], r['domain'] or '', r['container'] or ''))
    return {'server': socket.gethostname(), 'primary_ip': origin, 'verified': verify,
            'applications': rows, 'warnings': warnings}


def print_wide(doc):
    print('AUTOKOM · Inventaire local · ' + doc['server'] + ' · IP publique configurée : ' + (doc['primary_ip'] or '-'))
    fields = ['DOMAINE', 'PROFIL', 'RELEASE', 'CONTENEUR', 'ETAT', 'HEALTH', 'IP DOCKER', 'PORT', 'ROUTAGE', 'HTTPS LOCAL']
    rows = [fields]
    for r in doc['applications']:
        rows.append([r['domain'] or '-', r['profile'], (r['release'] or '-')[:8], r['container'] or '-',
                     r['status'] + ('/pending' if r['pending_release'] else ''), r['health'] or '-', ','.join(r['docker_ips']) or '-',
                     str(r['local_port'] or '-'), r['route'], str(r['local_https'] or '-')])
    widths = [max(len(row[i]) for row in rows) for i in range(len(fields))]
    for row in rows: print('  '.join(value.ljust(width) for value, width in zip(row, widths)).rstrip())
    print(f"BILAN : {len({r['environment'] for r in doc['applications'] if r['environment']})} environnement(s) · "
          f"{sum(r['profile'] == 'untracked' for r in doc['applications'])} conteneur(s) non rattaché(s).")
    if not doc['verified']: print('DNS/HTTPS non testés ; utiliser --verify pour contrôler le routage public et HTTPS local.')
    for warning in doc['warnings']: print('  ! ' + warning)


def main(argv=None):
    parser = argparse.ArgumentParser(prog='autokom apps')
    sub = parser.add_subparsers(dest='action', required=True)
    listing = sub.add_parser('list', help='Inventaire des publications et conteneurs locaux')
    listing.add_argument('-o', '--output', choices=('wide', 'json'), default='wide')
    listing.add_argument('--verify', action='store_true', help='Tester les DNS publics et HTTPS local (sans modifier)')
    args = parser.parse_args(argv)
    if os.geteuid() != 0:
        raise InventoryError('Utiliser sudo autokom apps list : état runtime réservé à root.')
    doc = collect(verify=args.verify)
    if args.output == 'json': print(json.dumps(doc, ensure_ascii=False, indent=2))
    else: print_wide(doc)
    return 0
