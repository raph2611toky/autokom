"""Trusted runtime egress, separate from AUTOKOM's private ingress bridge."""
import json
import re
from pathlib import Path

NAME = re.compile(r'autokom-egress-[0-9a-f]{20}\Z')
LABEL = 'mg.ikom.autokom.egress'
DROPIN = Path('/etc/systemd/system/docker.service.d/90-autokom-egress.conf')
POLICY = Path('/etc/autokom/network/autokom-egress.nft')


def network_name(scope):
    if not re.fullmatch(r'[0-9a-f]{20}', scope):
        raise ValueError('Identifiant de sortie réseau invalide.')
    return 'autokom-egress-' + scope


def bridge_name(name):
    if not isinstance(name, str) or not NAME.fullmatch(name):
        raise ValueError('Nom de sortie réseau invalide.')
    return 'ake-' + name[-20:][:11]


def validate_network(item, name):
    if not isinstance(item, dict):
        return False
    options = item.get('Options') or {}
    labels = item.get('Labels') or {}
    return (item.get('Name') == name and bool(item.get('Id')) and
            item.get('Internal') is False and item.get('Driver') == 'bridge' and
            item.get('EnableIPv6') is False and item.get('EnableIPv4', True) is True and
            options.get('com.docker.network.bridge.name') == bridge_name(name) and
            options.get('com.docker.network.bridge.enable_ip_masquerade') == 'true' and
            options.get('com.docker.network.bridge.enable_icc') == 'false' and
            labels.get(LABEL) == name)


def prepare(name, execute, inspect):
    """Reapply host policy before connecting a workload; never fall back to bridge."""
    if not NAME.fullmatch(name) or not DROPIN.is_file() or not POLICY.is_file():
        raise ValueError('AUTOKOM_EGRESS_SETUP_REQUIRED: exécuter scripts/network/setup-egress.sh --apply.')
    version = execute(['docker','version','--format','{{.Server.Version}}'], timeout=12).strip()
    if not re.match(r'^(?:2[89]|[3-9][0-9]|[1-9][0-9]{2,})\.', version):
        raise ValueError('AUTOKOM_EGRESS_DOCKER_VERSION: Docker Engine >= 28 requis.')
    dependencies = execute(['systemctl','show','--property=Requires','--value','docker.service'],timeout=12).split()
    if 'autokom-egress-policy.service' not in dependencies:
        raise ValueError('AUTOKOM_EGRESS_SETUP_REQUIRED: dépendance de démarrage Docker absente.')
    # The broker does not receive CAP_NET_ADMIN. A root-owned systemd unit
    # installs the fixed policy atomically. It has no customer parameters.
    execute(['systemctl','start','autokom-egress-policy.service'], timeout=30)
    result = inspect(['docker','network','inspect',name], capture_output=True,text=True,timeout=12)
    if result.returncode:
        execute(['docker','network','create','--driver','bridge','--ipv6=false',
                 '--opt','com.docker.network.bridge.name='+bridge_name(name),
                 '--opt','com.docker.network.bridge.enable_ip_masquerade=true',
                 '--opt','com.docker.network.bridge.enable_icc=false',
                 '--label',LABEL+'='+name,name],timeout=30)
    doc = json.loads(execute(['docker','network','inspect',name],timeout=12,max_output=65536))
    if not isinstance(doc,list) or len(doc)!=1 or not validate_network(doc[0],name):
        raise ValueError('AUTOKOM_EGRESS_NETWORK_INVALID: réseau de sortie non conforme.')
    return name
