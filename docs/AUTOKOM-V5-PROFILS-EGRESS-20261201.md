# AUTOKOM V5 — sélection des recettes et accès externe

Correctif cumulatif V4 + V5, construit sur e16d9bb avec V2, V3 et V4 appliqués. Ne pas écraser des changements ultérieurs non vérifiés.

## Déploiement

Après extraction à la racine, tests, commit et push sur main, sur l'hôte :

```sh
sudo autokom update
cd /opt/autokom/source
sudo bash scripts/network/setup-egress.sh --check
sudo bash scripts/network/setup-egress.sh --apply
sudo autokom app deploy --check && sudo autokom app deploy
sudo autokom app frontend deploy --check && sudo autokom app frontend deploy --apply
```

Redémarrer `autokom-platform-broker` et `autokom-deployment-worker` en dehors des déploiements. Recharger la page avec Ctrl+Maj+R. Le mode HA reste suspendu ; ne pas utiliser les commandes HA pour déployer ce patch.

La procédure egress nécessite Docker Engine >= 28, nftables et systemd. Le script installe une table nftables dédiée et une dépendance de démarrage Docker ; il ne redémarre pas Docker, ne change pas les DNS et ne modifie aucun conteneur existant. Ne pas lancer `nft flush ruleset` ni recharger un fichier de firewall qui efface toutes les tables. Après une modification du pare-feu global, revalider la table `inet autokom_egress` avant de poursuivre ; ne jamais désactiver UFW ou les protections GCP pour contourner un échec.

## Recettes

Chaque dossier est analysé indépendamment. Une recette détectée est sélectionnée par défaut ; un choix explicite compatible est conservé tant que la branche et le dossier ne changent pas. Un ancien choix Vite est remplacé si Flask est détecté. Un profil non pris en charge bloque la publication ; la construction contrôle encore les dépendances et les points d'entrée. Le rôle frontend/backend ne bloque pas les profils serveur approuvés.

Pour Flask/Flask, le frontend utilise `API_URL` (nom modifiable), avec l'alias Docker privé du backend au runtime. Les profils de compilation JS gardent leurs préfixes. Les secrets de base externe sont acceptés dans les recettes serveur et injectés au runtime, pas au build. Une conversion vers un profil statique exige le retrait préalable des secrets serveur. Les identifiants ne doivent jamais être dans Git ou dans des variables publiques, notamment `VITE_*`, `NEXT_PUBLIC_*`.

## Réseau

Les nouveaux déploiements serveur reçoivent deux réseaux : le bridge interne d'origine (ingress et alias privés) et un bridge NAT IPv4 de sortie par environnement, avec priorité de passerelle 1. Le broker vérifie le réseau, sa marque et la politique installée. Aucun port Docker n'est publié. Les flux TCP vers les IPv4 publiques et DNS UDP sont autorisés par la table dédiée, sous réserve des autres politiques du système. Le trafic vers les plages privées/spéciales et métadonnées cloud, vers le serveur via le bridge de sortie, et les connexions entrantes non sollicitées sur le bridge de sortie sont bloqués. Le réseau interne d'origine et ses politiques ne sont pas modifiés. IPv6 n'est pas pris en charge par cette sortie. Aucun changement dans les workers HA GCP.

Les applications déjà démarrées doivent être republiées normalement pour recevoir le second réseau ; ne pas attacher le bridge Docker par défaut manuellement. Les sites statiques conservent leur réseau interne. Les bases externes ne sont ni provisionnées ni migrées automatiquement : l'application doit fournir son pilote, ses variables, son accès réseau autorisé et sa configuration TLS. Pour Supabase sur IPv4 utiliser le Session pooler (5432) ou la connexion directe avec l'option IPv4. Privilégier la validation du certificat (`verify-full` et CA appropriée lorsque le pilote le permet). Ne pas imprimer la chaîne de connexion dans les logs.

## Contrôles sur l'hôte

```sh
sudo nft list table inet autokom_egress
sudo autokom apps list --verify
docker network ls --filter label=mg.ikom.autokom.egress
```

Utiliser un conteneur serveur fraîchement publié pour vérifier une résolution DNS et une connexion TCP au nom public de la base (sans identifiants), puis valider l'authentification et TLS via l'application elle-même. Les tests unitaires hors ligne ne prouvent pas la connectivité réelle GCP, Docker, nftables ou Supabase.
