#!/usr/bin/env python3
"""Central feature gate for temporarily suspending AUTOKOM cloud HA.

The HA configuration remains in the repository. A root-only flag under
/etc/autokom/secrets controls whether cloud workers, autosync and HA UI/API are active.
Missing or malformed configuration is always interpreted as disabled.
"""
from __future__ import annotations

import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile

HA_CONFIG = Path('/etc/autokom/secrets/ha-mode.env')
HA_UNITS = (
    'autokom-ha-autopublish.timer',
    'autokom-ha-autopublish.service',
    'autokom-ha-delivery.timer',
    'autokom-ha-delivery.service',
    'autokom-ha-worker-sync.timer',
    'autokom-ha-worker-sync.service',
    'autokom-ha-metrics.service',
)
_TRUE = {'1', 'true', 'yes', 'on'}
_KEY = re.compile(r'^[A-Z][A-Z0-9_]{1,90}$')


class HAFeatureError(RuntimeError):
    pass


def _read_file(path: Path) -> dict[str, str]:
    if path.is_symlink():
        raise HAFeatureError('Configuration HA symbolique refusée.')
    if not path.exists():
        return {}
    try:
        info = path.stat(follow_symlinks=False)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or
                info.st_mode & 0o022 or info.st_size > 4096):
            raise HAFeatureError('Configuration HA non sûre : fichier root, non modifiable par groupe/autres, 4 Kio maximum attendu.')
        values: dict[str, str] = {}
        for raw in path.read_text(encoding='utf-8').splitlines():
            line = raw.strip()
            if not line or line.startswith('#'):
                continue
            if '=' not in line:
                raise HAFeatureError('Configuration HA malformée.')
            key, value = line.split('=', 1)
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if not _KEY.fullmatch(key) or '\x00' in value or '\n' in value or '\r' in value:
                raise HAFeatureError('Configuration HA malformée.')
            values[key] = value
        return values
    except HAFeatureError:
        raise
    except (OSError, UnicodeError) as exc:
        raise HAFeatureError('Lecture de la configuration HA impossible.') from exc


def is_enabled(*, path: Path = HA_CONFIG, environ=None) -> bool:
    """Return the HA flag; absent/invalid configuration fails closed."""
    try:
        values = _read_file(Path(path))
        if Path(path).exists():
            raw = values.get('AUTOKOM_HA_ENABLED', 'false')
        else:
            env = os.environ if environ is None else environ
            raw = env.get('AUTOKOM_HA_ENABLED', 'false')
        return str(raw).strip().lower() in _TRUE
    except HAFeatureError:
        return False


def set_enabled(enabled: bool, *, path: Path = HA_CONFIG) -> None:
    """Atomically write the non-secret central HA feature flag (root only)."""
    if os.geteuid() != 0:
        raise HAFeatureError('Modification du mode HA : root requis.')
    path = Path(path)
    parent = path.parent
    if parent.is_symlink():
        raise HAFeatureError('Répertoire de configuration HA symbolique refusé.')
    parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    parent_info = parent.stat(follow_symlinks=False)
    if not stat.S_ISDIR(parent_info.st_mode) or parent_info.st_uid != 0 or parent_info.st_mode & 0o077:
        raise HAFeatureError('Répertoire de configuration HA non privé.')
    if path.is_symlink():
        raise HAFeatureError('Fichier de configuration HA symbolique refusé.')
    if path.exists():
        _read_file(path)
    fd, temp_name = tempfile.mkstemp(prefix='.ha-mode-', dir=str(parent))
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            os.fchmod(stream.fileno(), 0o600)
            os.fchown(stream.fileno(), 0, 0)
            stream.write('AUTOKOM_HA_ENABLED=' + ('true' if enabled else 'false') + '\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, path)
        os.chmod(path, 0o600)
        os.chown(path, 0, 0)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def _systemctl(*args: str) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(['systemctl', *args], capture_output=True, text=True,
                              timeout=20, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise HAFeatureError('systemctl indisponible pendant la suspension HA.') from exc


def unit_states() -> list[dict[str, str]]:
    rows = []
    for unit in HA_UNITS:
        active = _systemctl('is-active', unit)
        enabled = _systemctl('is-enabled', unit)
        load = _systemctl('show', '--property=LoadState', '--value', unit)
        rows.append({
            'unit': unit,
            'load': (load.stdout or 'unknown').strip() if load.returncode == 0 else 'unknown',
            'active': (active.stdout or 'inactive').strip() if active.returncode == 0 else 'inactive',
            'enabled': (enabled.stdout or 'disabled').strip() if enabled.returncode == 0 else 'disabled',
        })
    return rows


def suspend_units() -> list[str]:
    """Stop all HA controllers and disable their timers without deleting files."""
    if os.geteuid() != 0:
        raise HAFeatureError('Suspension des services HA : root requis.')
    changed: list[str] = []
    for row in unit_states():
        unit = row['unit']
        if row['load'] == 'not-found':
            continue
        if row['active'] == 'active':
            result = _systemctl('stop', unit)
            if result.returncode:
                raise HAFeatureError('Arrêt systemd impossible : ' + unit)
            changed.append('arrêt ' + unit)
        if row['enabled'] in ('enabled', 'enabled-runtime', 'linked', 'linked-runtime', 'alias'):
            result = _systemctl('disable', unit)
            if result.returncode:
                raise HAFeatureError('Désactivation systemd impossible : ' + unit)
            changed.append('désactivation ' + unit)
    result = _systemctl('daemon-reload')
    if result.returncode:
        raise HAFeatureError('systemctl daemon-reload a échoué.')
    return changed
