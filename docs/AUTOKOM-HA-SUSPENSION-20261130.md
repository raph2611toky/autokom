# AUTOKOM — suspension temporaire de la haute disponibilité (30 novembre 2026)

## Base du correctif V2

Fusion à trois voies du correctif mono-serveur avec `e16d9bb`, à appliquer au merge `8b3d855` ; les huit conflits sont résolus et les évolutions WireGuard, restauration, estimation des ressources sont conservées. `autokom update` vérifie les marqueurs Git dans le commit distant et la syntaxe des fichiers Python modifiés avant fast-forward. Le CLI déjà cassé doit être réparé par `git pull --ff-only` après publication du correctif.

## Objectif

Revenir au mode mono-serveur : `instance-20261028-090021` héberge les applications et reste l'unique cible des nouveaux déploiements.

La haute disponibilité est **désactivée par défaut**. Son code et ses configurations sont conservés pour une restauration ultérieure.

Le changement ne modifie pas le pipeline local : GitHub, Jenkins, BuildKit, Docker, contrôles DevSecOps, Nginx et Certbot restent utilisés sur le serveur principal.

## 1. Activer le mode mono-serveur

Après installation des fichiers du correctif et mise à jour du Core :

```bash
sudo autokom iac ha suspend --check
sudo autokom iac ha suspend --apply
```

Cette commande :
- écrit `AUTOKOM_HA_ENABLED=false` dans `/etc/autokom/secrets/ha-mode.env` ;
- arrête et désactive les timers/services `autokom-ha-autopublish`, `autokom-ha-delivery`, `autokom-ha-worker-sync` et `autokom-ha-metrics` s'ils existent ;
- conserve les fichiers, les files locales, les manifestes GCS, les images et les modules Terraform/Ansible.

Le fichier central est root-only. Les services Django reçoivent ce paramètre par `EnvironmentFile` ; si le paramètre est absent, Django utilise également `false`.

`autokom update` ne redémarre pas les services. Après avoir vérifié qu'aucun déploiement n'est en cours, redémarrer le backend et le worker pour charger le mode central :

```bash
sudo systemctl restart autokom-backend
sudo systemctl restart autokom-deployment-worker
sudo systemctl restart autokom-platform-broker
```

Le correctif ajoute aussi `EnvironmentFile=-/etc/autokom/secrets/ha-mode.env` aux modèles systemd backend et worker. Si les unités présentes sur le serveur ne sont pas encore à jour, réinstaller les unités depuis le Core puis faire `sudo systemctl daemon-reload`.

## 2. Vérifier le serveur principal et les DNS

Le serveur principal est actuellement `instance-20261028-090021`, zone `us-central1-a`. L'adresse externe affichée dans la capture est `136.116.89.163`, mais il faut la relire dans GCP avant l'opération :

```bash
gcloud compute instances describe instance-20261028-090021 \
  --zone=us-central1-a \
  --project=plucky-stacker-480421-c4 \
  --format='get(networkInterfaces[0].accessConfigs[0].natIP)'
```

Vérifier les domaines applicatifs (exemples) :

```bash
dig +short myportfolio.auto.ikom.mg A
dig +short portfolio-18c30774.auto.ikom.mg A
dig +short cv-admin-dashboard-lady.auto.ikom.mg A
dig +short mon-doudou.auto.ikom.mg A
```

Chaque domaine doit être dirigé vers le serveur principal et non vers l'IP du Load Balancer HA `35.186.239.102`. Si Cloudflare Proxy est activé, vérifier l'adresse d'origine dans le tableau DNS Cloudflare : `dig` peut retourner les IP du proxy au lieu de l'origine.

Le script de nettoyage ne modifie jamais les DNS. Il exige donc une confirmation explicite avant de supprimer le Load Balancer.

## 3. Prévisualiser puis supprimer les ressources GCP HA

Prévisualiser sans mutation :

```bash
sudo autokom iac ha teardown --check
```

Après vérification des domaines et du serveur principal :

```bash
sudo autokom iac ha teardown --apply --domains-on-main
```

Saisir exactement `SUPPRIMER-AUTOKOM-HA` à la confirmation.

Le nettoyage cible uniquement les ressources AUTOKOM HA du projet `plucky-stacker-480421-c4` :
- autoscaler attaché au MIG régional (via `gcloud compute instance-groups managed stop-autoscaling`) ;
- MIG régional `autokom-ha-rmig` et ses VM `autokom-ha-web-*` ;
- Load Balancer HTTP/HTTPS, URL map, backends et IP globale `autokom-ha-lb-ip` ;
- backends, health checks et NEGs applicatifs `ak-*` créés par le contrôleur ;
- firewall rules, templates, Cloud NAT/Router et compte de service HA, uniquement lorsque les vérifications montrent qu'ils ne sont pas partagés avec d'autres VM.

La suppression du MIG supprime également ses instances gérées. Le script vérifie avant et après l'opération que le serveur principal existe, reste `RUNNING` et conserve la même IP publique.

### Ressources volontairement conservées

- Le serveur principal `instance-20261028-090021` ;
- les applications, conteneurs et données locales du serveur principal ;
- les domaines DNS et certificats Nginx/Certbot ; les ressources Certificate Manager (carte, certificat wildcard, autorisation DNS) sont conservées pour réutilisation ;
- le bucket GCS d'état HA ;
- le dépôt Artifact Registry et les images ;
- les templates d'instances et le compte de service HA (sans VM active, sans coût de calcul) ;
- le code Terraform, Ansible, les scripts HA et les configurations de référence.

Le bucket et Artifact Registry sont conservés pour faciliter une future réactivation ; ils peuvent encore générer des frais de stockage.

## 4. Contrôles après nettoyage

```bash
sudo autokom iac ha suspend --check
gcloud compute instances list --project=plucky-stacker-480421-c4
sudo systemctl list-timers --all | grep autokom-ha
```

Les nouveaux déploiements AUTOKOM doivent utiliser uniquement le serveur principal. Les modules HA restent présents mais inactifs.

## 5. Réactivation future

Ne pas passer `AUTOKOM_HA_ENABLED=true` tant que les ressources GCP ne sont pas restaurées et vérifiées.

La future réactivation devra suivre cet ordre :
1. recréer le MIG, l'autoscaler, le Load Balancer et les ressources réseau depuis Terraform ;
2. vérifier les workers et les contrôles de santé ;
3. réinstaller/activer les services HA ;
4. définir `AUTOKOM_HA_ENABLED=true` dans `/etc/autokom/secrets/ha-mode.env` ;
5. redémarrer le backend et le worker, puis vérifier une livraison HA avec une application de test.

Le correctif n'efface aucune configuration Terraform HA et ne change pas le serveur principal.
