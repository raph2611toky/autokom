#!/usr/bin/env bash
set -euo pipefail
base=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
if [[ $EUID -ne 0 ]]; then echo 'Exécuter avec sudo.' >&2; exit 1; fi
if [[ $# -ne 1 || ( $1 != --check && $1 != --apply ) ]]; then echo 'Usage: setup-egress.sh --check|--apply' >&2; exit 2; fi
command -v nft >/dev/null || { echo 'nftables manquant. Installer le paquet nftables sans activer de flush global.' >&2; exit 1; }
# Explicit modern Docker feature: multiple networks and default gateway priority.
version=$(docker version --format '{{.Server.Version}}')
[[ ${version%%.*} =~ ^[0-9]+$ && ${version%%.*} -ge 28 ]] || { echo 'Docker Engine >= 28 requis pour la sortie filtrée.' >&2; exit 1; }
docker run --help | grep -- '--network' >/dev/null || exit 1
nft -c -f "$base/autokom-egress.nft"
if [[ $1 == --check ]]; then echo 'Politique de sortie valide (aucune modification).'; exit 0; fi
install -d -m 0755 /etc/autokom/network /etc/systemd/system/docker.service.d
install -m 0644 "$base/autokom-egress.nft" /etc/autokom/network/autokom-egress.nft
install -m 0644 "$base/autokom-egress-policy.service" /etc/systemd/system/autokom-egress-policy.service
install -m 0644 "$base/docker-egress.conf" /etc/systemd/system/docker.service.d/90-autokom-egress.conf
systemctl daemon-reload
systemctl start autokom-egress-policy.service
nft list table inet autokom_egress >/dev/null
echo 'Sortie Internet filtrée prête. Docker et les applications existantes ne sont pas redémarrés.'
