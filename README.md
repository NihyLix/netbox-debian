# NetBox sur Debian 13

Installation native pour une VM Proxmox dédiée. PostgreSQL, Redis, Gunicorn, le worker NetBox et Nginx sont gérés par systemd. À la première installation, le script interroge GitHub pour obtenir la dernière version stable. Il l’installe si elle appartient à NetBox 4.x. Si GitHub annonce une version majeure ultérieure comme dernière stable, l’installation s’arrête.

## Sommaire

- [1. Préparer la VM](#1-préparer-la-vm)
- [2. Installer et vérifier](#2-installer-et-vérifier)
- [3. Exploiter](#3-exploiter)
- [4. Restaurer après un incident](#4-restaurer-après-un-incident)
- [5. Comprendre le script](#5-comprendre-le-script)
- [6. Diagnostiquer](#6-diagnostiquer)
- [7. Durcissement et points de validation](#7-durcissement-et-points-de-validation)

## 1. Préparer la VM

Les exemples utilisent `192.0.2.10` pour Traefik, `192.0.2.20` pour la VM et `netbox.example.internal` pour le nom de service. Remplacer ces valeurs par celles de l’environnement.

| Source | Destination | Flux |
| --- | --- | --- |
| Poste utilisateur autorisé | Traefik | HTTPS TCP 443 |
| Traefik | VM NetBox | HTTPS TCP 8443 |
| Réseau d’administration | VM NetBox | SSH selon la politique du site |
| VM NetBox | Dépôts Debian, GitHub et PyPI | Téléchargements APT, Git et pip |
| VM NetBox | Résolveurs et source de temps autorisés | DNS et NTP selon le réseau |

Traefik termine le TLS côté utilisateur et ouvre une seconde connexion TLS vers Nginx. Nginx sert les fichiers statiques et achemine les requêtes applicatives vers Gunicorn sur `127.0.0.1:8001`. NetBox dialogue avec PostgreSQL par socket Unix et Redis via `127.0.0.1:6379`.

### Prérequis

- Debian 13 minimal avec systemd, une IPv4 fixe, une résolution DNS fonctionnelle et un accès sortant aux dépôts Debian, à GitHub et à PyPI. Prévoir 2 vCPU, 4 à 8 Gio de RAM et 40 Gio de disque pour démarrer, puis ajuster selon l’inventaire et les sauvegardes.
- Sur Stormshield, autoriser TCP 8443 vers la VM depuis l’IPv4 source de Traefik. Réserver SSH au réseau d’administration. Le backend Web TCP 8001 reste en boucle locale. PostgreSQL utilise un socket Unix côté application et Redis reste en boucle locale avec la configuration Debian par défaut. Vérifier les écoutes avec `ss -lntp`.
- Créer le DNS de NetBox vers Traefik. Préparer un certificat backend dont le SAN contient ce FQDN, ainsi que sa chaîne et sa clé, depuis votre PKI. Sur la VM, placer la chaîne dans `/etc/netbox-tls/fullchain.pem` et la clé dans `/etc/netbox-tls/privkey.pem`. Réserver ce dossier à root et appliquer les droits 0600 à la clé.
- Récupérer le dépôt privé depuis un poste GitHub autorisé et transférer le script sur la VM. L’accès à ce dépôt privé est uniquement nécessaire pour récupérer le script. Les mises à jour NetBox utilisent le dépôt officiel public.

### Placer le certificat backend

Depuis un répertoire qui contient le certificat avec la chaîne et sa clé, exécuter sur la VM.

```bash
sudo install -d -o root -g root -m 0700 /etc/netbox-tls
sudo install -o root -g root -m 0644 ./fullchain.pem /etc/netbox-tls/fullchain.pem
sudo install -o root -g root -m 0600 ./privkey.pem /etc/netbox-tls/privkey.pem
sudo openssl x509 -in /etc/netbox-tls/fullchain.pem -noout -subject -issuer -dates -ext subjectAltName
```

Le certificat présenté par Nginx doit couvrir le FQDN dans son SAN. La CA utilisée pour vérifier ce certificat doit être disponible sur Traefik. Le certificat présenté aux navigateurs est configuré séparément sur Traefik.

## 2. Installer et vérifier

Depuis le dossier qui contient le script, adapter les deux paramètres et exécuter les commandes dans l’ordre. Attendre la confirmation de la fin de chaque étape. Le premier lancement télécharge l’application, installe ses dépendances et prépare sa base.

```bash
sudo bash netbox-debian.sh install netbox.example.internal 192.0.2.10
sudo netbox-deploy admin
sudo netbox-deploy health
sudo netbox-deploy backup
systemctl list-timers 'netbox-managed-*' 'apt-daily-upgrade.timer'
```

La commande `admin` demande les informations du premier compte de façon interactive. Une nouvelle exécution de `install` avec les mêmes paramètres réapplique les unités et vérifie l’instance, en conservant la base, la version, les secrets et la configuration Python. Le FQDN et l’IP du proxy sont fixés au premier déploiement. Modifier ces valeurs suppose de mettre à jour ensemble le DNS, le certificat, Traefik, Nginx et la configuration NetBox. Ce script cible une VM neuve dédiée.

### Traefik

Exemple de configuration dynamique avec le fournisseur de fichiers. Adapter l’entrypoint, les adresses, le certificat du frontal et le chemin de la CA, situé sur **Traefik**. Utiliser l’adresse réellement observée par Nginx si un équipement fait du SNAT entre les deux. Publier le frontal sur le réseau interne ou le VPN d’administration selon les utilisateurs visés.

```yaml
http:
  routers:
    netbox:
      rule: "Host(`netbox.example.internal`)"
      entryPoints: [websecure]
      service: netbox
      tls: {}
  services:
    netbox:
      loadBalancer:
        passHostHeader: true
        serversTransport: netbox-tls
        servers:
          - url: https://192.0.2.20:8443
  serversTransports:
    netbox-tls:
      serverName: netbox.example.internal
      rootCAs:
        - /etc/traefik/certs/ca-reseau.pem
```

Configurer le certificat du frontal dans Traefik selon l’installation existante. Depuis un poste autorisé, vérifier que l’URL HTTPS affiche la page de connexion, que la connexion fonctionne et que les ressources statiques se chargent. Après renouvellement du certificat backend, exécuter `sudo nginx -t && sudo systemctl reload nginx`.

## 3. Exploiter

### Commandes disponibles

Exécuter les commandes ci-dessous avec `sudo`. `help` est disponible sans privilèges.

| Commande | Effet |
| --- | --- |
| `bash netbox-debian.sh install FQDN IP_TRAEFIK` | Prépare la VM, applique les configurations gérées et installe ou vérifie NetBox. Copie le script sous `/usr/local/sbin/netbox-deploy`. |
| `netbox-deploy help` | Affiche la syntaxe. |
| `netbox-deploy admin` | Lance la création interactive d’un superutilisateur Django. À réserver à l’initialisation ou à un besoin d’administration identifié. |
| `netbox-deploy health` | Vérifie les services Web et worker, PostgreSQL, Redis, le HTTP local et l’espace disque. |
| `netbox-deploy backup` | Contrôle l’espace puis crée une sauvegarde à chaud. La rotation dépend de `maintenance`. |
| `netbox-deploy maintenance` | Exécute la sauvegarde, les contrôles d’exploitation et le nettoyage planifié. |
| `netbox-deploy check-update` | Affiche la situation par rapport à la dernière version stable publiée sur GitHub. Aucun déploiement. |
| `netbox-deploy update` | Applique un correctif plus récent de la branche mineure installée. Une exécution manuelle peut déclencher une interruption immédiate. |
| `netbox-deploy upgrade vX.Y.Z` | Installe le tag stable précisé, plus récent et de la même majeure. Une exécution manuelle peut déclencher une interruption immédiate. |

### Horaires et mises à jour

| Horaire de Paris | Tâche |
| --- | --- |
| Tous les jours à 01 h 45 | Contrôle d’espace, sauvegarde PostgreSQL et fichiers, contrôle de lisibilité, alerte locale sur l’expiration du certificat à J−14, contrôle des services, suppression des sessions expirées et rotation des archives à 30 jours. |
| Dimanche à 03 h 15 | Recherche et application des correctifs stables de la branche mineure déjà installée, avec sauvegarde à froid, migration et contrôle applicatif. |
| Tous les jours à partir de 05 h 30 | Correctifs de sécurité Debian via unattended-upgrades avec un décalage aléatoire de 15 minutes. Redémarrage système à planifier en présence d’un indicateur `/run/reboot-required`. |

```bash
sudo netbox-deploy check-update
sudo netbox-deploy update
sudo journalctl -t netbox-deploy -n 100
sudo journalctl -u 'netbox-managed-*' -u apt-daily-upgrade.service --since today
```

Pour changer de branche mineure, lire les notes intermédiaires, tester la restauration et la montée de version sur une VM de recette, puis lancer `sudo netbox-deploy upgrade vX.Y.Z` avec le tag validé de la majeure 4. La fenêtre de mise à jour interrompt le service et les intégrations pendant la sauvegarde et la migration. Les extensions et dépendances Python locales demandent une validation distincte. Suspendre l’application automatique pendant ces travaux avec `sudo touch /etc/netbox-deploy/pause-auto-update` ou désactiver son minuteur. La commande `check-update` permet de connaître la dernière version stable.

Pour suspendre `update`, y compris un lancement manuel de cette commande, utiliser `sudo touch /etc/netbox-deploy/pause-auto-update`. Retirer le fichier avec `sudo rm /etc/netbox-deploy/pause-auto-update` pour réautoriser l’application des correctifs. Le marqueur permet toujours `check-update` et `upgrade`. Quand un correctif est disponible, un `update` suspendu peut apparaître en échec dans systemd. Pour suspendre uniquement la planification, utiliser `sudo systemctl disable --now netbox-managed-update.timer`. Réactiver avec `sudo systemctl enable --now netbox-managed-update.timer`. Une nouvelle exécution de `install` réactive les minuteurs gérés.

La maintenance quotidienne manquée peut s’exécuter au redémarrage grâce à `Persistent=true`. La fenêtre NetBox du dimanche utilise `Persistent=false`. Les services de maintenance et de mise à jour disposent chacun d’un délai systemd de 90 minutes.

### Sauvegardes et rétention

Les sauvegardes sont stockées dans `/var/backups/netbox-managed`. Chaque jeu contient un export PostgreSQL, l’archive des fichiers et secrets NetBox, la version et les empreintes SHA-256. La sauvegarde quotidienne est à chaud. En cas d’écriture simultanée d’une pièce jointe, prendre la sauvegarde à froid de la mise à jour comme référence de cohérence. Redis contient les caches et files de tâches. Ces files ne sont pas incluses dans le dump logique. Le certificat backend et sa clé sont gérés à part. Restreindre l’accès aux archives, les répliquer hors VM et tester périodiquement une restauration. Sur Proxmox, programmer aussi le backup PBS de la VM et vérifier qu’il englobe les disques applicatifs.

## 4. Restaurer après un incident

Faire un exercice sur une VM de recette isolée. La procédure ci-dessous concerne une mise à jour interrompue avec un jeu pré-migration disponible sur la VM d’origine. Pour une perte complète de la VM, repartir d’une restauration PBS isolée et vérifier la cohérence du code, de la base, des fichiers NetBox et du TLS avant remise en réseau.

### Identifier le jeu et restaurer dans une base de reprise

Le fichier `/var/lib/netbox-managed/upgrade.pending` indique l’ancienne version, la cible et le répertoire de sauvegarde. Nginx répond HTTP 503 au proxy autorisé tant que le fichier existe. Pendant la procédure, conserver ce fichier et contrôler les changements depuis la console ou SSH. Vérifier qu’aucune exécution manuelle ou planifiée de mise à jour n’est encore active avant d’arrêter les minuteurs et l’application.

```bash
sudo cat /var/lib/netbox-managed/upgrade.pending
sudo systemctl status netbox-managed-update.service netbox-managed-maintenance.service
sudo systemctl stop netbox-managed-update.timer netbox-managed-maintenance.timer
sudo systemctl stop netbox-managed-web netbox-managed-worker
sudo journalctl -u netbox-managed-update.service -n 150
sudo -i
```

Exécuter la suite dans un shell root. Affecter à `backup_dir` le chemin complet relevé dans le marqueur. Si une commande échoue, interrompre la procédure et examiner le message avant de continuer.

```bash
backup_dir='/var/backups/netbox-managed/REMPLACER_PAR_LE_JEU'
cd "$backup_dir"
sha256sum -c SHA256SUMS
old_release=$(cat version)
printf 'Version à remettre en service %s\n' "$old_release"
test -x "/opt/netbox-managed/releases/$old_release/venv/bin/gunicorn"
tar -tzf files.tar.gz
runuser -u postgres -- createdb -O netbox netbox_recovery
runuser -u postgres -- pg_restore --exit-on-error -d netbox_recovery < netbox.dump
runuser -u postgres -- psql -X -v ON_ERROR_STOP=1 -d postgres \
  -c 'REVOKE CONNECT ON DATABASE netbox_recovery FROM PUBLIC;'
runuser -u postgres -- psql -X -v ON_ERROR_STOP=1 -d netbox_recovery \
  -c 'SELECT count(*) FROM django_migrations;'
```

Si `netbox_recovery` existe déjà, examiner son origine et choisir un nouveau nom cohérent pour toutes les commandes. Après contrôle du contenu restauré, vérifier l’absence de sessions et basculer les bases sous transaction. Le nom horodaté conserve l’état en échec pour diagnostic.

```bash
runuser -u postgres -- psql -X -d postgres \
  -c "SELECT datname, pid, usename FROM pg_stat_activity WHERE datname IN ('netbox','netbox_recovery');"

failed_db="netbox_failed_$(date -u +%Y%m%d%H%M%S)"
runuser -u postgres -- psql -X -v ON_ERROR_STOP=1 -v failed_db="$failed_db" -d postgres <<'SQL'
BEGIN;
ALTER DATABASE netbox RENAME TO :"failed_db";
ALTER DATABASE netbox_recovery RENAME TO netbox;
COMMIT;
SQL
```

Pour une reprise complète, restaurer les fichiers du même jeu. Conserver une copie de la configuration et des données présentes. Extraire uniquement une archive créée et conservée sous votre contrôle. Vérifier la compatibilité des propriétaires et groupes avant toute restauration sur une autre VM.

```bash
rescue_dir=$(mktemp -d /var/backups/netbox-managed/.rescue.XXXXXX)
cp -a /etc/netbox-deploy "$rescue_dir/"
cp -a /var/lib/netbox-managed/{media,scripts,reports} "$rescue_dir/"
tar -xzf "$backup_dir/files.tar.gz" -C "$rescue_dir"
printf 'Archives extraites sous %s/etc et %s/var\n' "$rescue_dir" "$rescue_dir"
```

Comparer les fichiers dans ces répertoires. Remettre en place les répertoires issus de l’archive avec `cp -a` après déplacement des répertoires d’origine à l’écart, afin d’éviter la fusion de données de dates différentes. Pour `/var/lib/netbox-managed`, remplacer individuellement `media`, `scripts` et `reports` en préservant `upgrade.pending`.

### Remettre en service

Adapter `fqdn`. Faire le test local pendant que Nginx maintient le 503 sur le chemin utilisateur.

```bash
fqdn='netbox.example.internal'
ln -sfn "/opt/netbox-managed/releases/$old_release" /opt/netbox-managed/.next
mv -Tf /opt/netbox-managed/.next /opt/netbox-managed/current
touch /run/netbox-deploy-allow-start
systemctl start netbox-managed-web netbox-managed-worker
systemctl is-active netbox-managed-web netbox-managed-worker
runuser -u netbox -- psql -X -d netbox -c 'SELECT 1;'
redis-cli -h 127.0.0.1 ping
curl -fsS -o /dev/null -w '%{http_code}\n' -H "Host: $fqdn" \
  -H 'X-Forwarded-Proto: https' http://127.0.0.1:8001/login/
```

Après obtention de HTTP 200 et validation des services, retirer l’autorisation temporaire puis le marqueur. Tester via Traefik, se connecter et vérifier quelques objets et pièces jointes. Réactiver uniquement les minuteurs qui étaient précédemment actifs. Si un test échoue avant l’ouverture, supprimer le fichier d’autorisation temporaire, arrêter les services et conserver le marqueur.

```bash
rm /run/netbox-deploy-allow-start /var/lib/netbox-managed/upgrade.pending
netbox-deploy health
systemctl start netbox-managed-maintenance.timer
# Réactiver la mise à jour lorsque la cause de l’échec est corrigée.
# systemctl start netbox-managed-update.timer
```

Le script conserve les versions déployées sous `releases`. Avant de retenter le même tag, déplacer son répertoire en échec hors de `releases`, après avoir vérifié que `current` pointe vers la version restaurée. En cas d’échec de la première installation, le marqueur peut indiquer qu’aucune sauvegarde n’existe. Sur une VM neuve sans données à conserver, corriger la cause et repartir d’un état initial connu, par exemple depuis le modèle Proxmox.

## 5. Comprendre le script

### Préparation et droits

| Bloc du script | Comportement |
| --- | --- |
| Démarrage | Bash arrête l’exécution sur une erreur non traitée, une variable absente ou un échec dans un pipeline. Le verrou `flock` sérialise les appels du script, avec une attente maximale de 120 secondes. Les exécutions manuelles écrivent aussi dans le journal sous le tag `netbox-deploy`. |
| Fonctions utilitaires | `usage` affiche l’aide, `log` horodate les messages et `die` termine en erreur. `as_user` et `as_pg` exécutent sous les comptes Linux `netbox` et `postgres`. `manage` utilise le Python du venv de la version visée pour lancer `manage.py`. `installed_release` lit le tag dans le marqueur de la version active. |
| `write_file` | Écrit dans un fichier temporaire au même emplacement, fixe groupe et permissions puis remplace le fichier si son contenu ou ses droits diffèrent. |
| `prepare_host` | Vérifie Debian 13, systemd et les fichiers TLS. Installe via APT Nginx, PostgreSQL, Redis, Python avec venv et dépendances de compilation, Git, curl, jq, OpenSSL, les mises à jour de sécurité et la synchronisation horaire. |
| Comptes et base | Crée si nécessaire le compte Linux `netbox` sans shell, le rôle PostgreSQL `netbox` sans droits d’administration et une base dont il est propriétaire. Retire le droit `CONNECT` à `PUBLIC` pour cette base et teste l’authentification locale depuis le compte de service. |
| `configure_services` | Génère les unités Web, worker, maintenance et mise à jour. Configure Nginx, désactive le site Nginx Debian par défaut s’il s’agit du lien standard, valide la syntaxe Nginx, recharge les services concernés et active les minuteurs. |
| `cleanup` | Nettoie les fichiers temporaires. En cas d’échec avant le marqueur, tente un redémarrage de l’ancienne version si elle avait été arrêtée. Après création du marqueur, arrête les services et maintient l’instance fermée pour reprise. |

### Fichiers et paramètres

| Chemin | Rôle |
| --- | --- |
| `/etc/netbox-deploy/site.env` | FQDN et IPv4 de Traefik. Lecture réservée à root. `install` valide la syntaxe et refuse des valeurs différentes lors d’une relance. |
| `/etc/netbox-deploy/configuration.py` | Paramètres NetBox. FQDN autorisé, origine CSRF HTTPS, PostgreSQL local, Redis avec bases 0 pour les tâches et 1 pour le cache, connexion obligatoire, session de 8 h, cookies Secure, débogage désactivé, chemins de stockage et fuseau Europe/Paris. Conservé lors d’une réinstallation. |
| `/etc/netbox-deploy/secrets.py` | Contient la clé Django et le secret des jetons API, générés localement. Accessible à root et au groupe de service. À conserver avec les sauvegardes de l’instance. |
| `/etc/nginx/sites-available/netbox-managed` | Configuration du backend HTTPS. TLS 1.2/1.3, taille de requête limitée à 25 Mio, journaux séparés, service statique et proxy vers Gunicorn. Seule l’IPv4 de Traefik est autorisée comme source et comme émetteur de `X-Forwarded-For`. |
| `/etc/systemd/system/netbox-managed-*.service` et `.timer` | Unités générées par `install`. Les services Web et worker tournent sous le compte `netbox`, avec le système de fichiers principalement en lecture seule et les données applicatives en écriture. Gunicorn utilise 3 processus, 2 threads par processus et un timeout de 120 s. |
| `/etc/apt/apt.conf.d/52netbox-deploy` | Active le cycle quotidien APT et limite les mises à jour automatiques au dépôt de sécurité Debian. Redémarrage automatique désactivé. |
| `/etc/systemd/system/apt-daily-upgrade.timer.d/60-netbox-deploy.conf` | Définit l’horaire du minuteur d’installation des correctifs Debian. |
| `/etc/systemd/journald.conf.d/60-netbox-deploy.conf` | Rend le journal systemd persistant et fixe une limite de 1 Gio pour le journal de la VM. |
| `/opt/netbox-managed/releases/<tag>` et `current` | Chaque tag a son répertoire et son venv. `current` pointe vers la version utilisée. `.deployed-version` fournit le tag lu par le script. |
| `/var/lib/netbox-managed/{media,scripts,reports}` | Données persistantes sous le compte de service, communes aux versions déployées. |
| `/var/lib/netbox-managed/upgrade.pending` | Marqueur de déploiement contenant l’ancienne version, la cible et le jeu de sauvegarde. Bloque l’accès via Nginx et les commandes normales du script. |
| `/run/netbox-deploy-allow-start` | Autorisation de démarrage locale et temporaire pour vérifier les services alors que le marqueur existe encore. |
| `/var/backups/netbox-managed` | Racine des sauvegardes en mode 0700. Un jeu est publié après validation de ses fichiers. |
| `/usr/local/sbin/netbox-deploy` | Copie locale du script utilisé par les opérateurs et les minuteurs. Pour adopter une nouvelle version du script, relancer `install` avec les mêmes arguments. |

`install` réécrit les fichiers Nginx, APT et systemd qu’il gère s’ils divergent de ses modèles. Consigner les adaptations de site et utiliser les fichiers de configuration séparés ou les surcharges systemd lorsque c’est possible. Une modification de `configuration.py` doit être validée avant redémarrage des services Web et worker.

### Détection, migration et validation

1. `latest_release` consulte l’API du projet officiel, puis vérifie que le résultat représente une publication stable. `update` cherche un correctif de la branche installée parmi les 100 publications les plus récentes si la dernière stable appartient à une autre branche.
2. `deploy` récupère le tag Git, journalise le commit et extrait une copie dans le répertoire de la cible. La configuration Python est raccordée par lien symbolique. Un répertoire cible existant interrompt le déploiement.
3. Sur une instance existante, le script arrête Web et worker, puis crée une sauvegarde avant migration. Il crée ensuite le marqueur de maintenance.
4. Le script de montée de version officiel `upgrade.sh` est exécuté sous le compte `netbox` dans la cible. Il prépare le venv, installe les dépendances, migre le schéma et prépare notamment les fichiers statiques. Le script local vérifie que Gunicorn existe, lance `manage.py check`, rend le répertoire à root et bascule `current`.
5. Le script démarre les services avec l’autorisation temporaire, puis tente jusqu’à 25 contrôles de santé. Le marqueur disparaît après succès. Une erreur de migration ou un contrôle final en échec demande la procédure de reprise.

### Sauvegarde et contrôles

- `backup` crée un dump PostgreSQL au format personnalisé et teste la lecture de son catalogue via `pg_restore --list`. Il vérifie la liste de l’archive compressée et calcule les empreintes des trois fichiers du jeu avant publication. Le suffixe du répertoire différencie deux jeux et son horodatage est en UTC. Ces contrôles vérifient la lisibilité et permettent une vérification d’intégrité. Le test de restauration est une opération distincte.
- `check_health` exige un worker et un service Web actifs, un `SELECT 1` avec le compte NetBox, la réponse Redis `PONG` et HTTP 200 sur `/login/` via Gunicorn. Il ne valide pas Traefik ni l’exécution effective d’une tâche de fond.
- `check_space` interrompt l’opération dès que l’utilisation atteint 85 % sur l’un des systèmes de fichiers hébergeant les sauvegardes, l’application, les données ou PostgreSQL.
- `maintenance` effectue d’abord la sauvegarde, puis contrôle le seuil de 14 jours du certificat et l’état de l’application. Si ces étapes passent, elle efface les sessions expirées et supprime les répertoires de sauvegarde correspondant à son motif et âgés d’au moins 30 jours. Elle signale `/run/reboot-required` s’il existe. La rotation et le signalement sont en fin de tâche.

## 6. Diagnostiquer

| Symptôme | Vérification |
| --- | --- |
| Installation refusée avant APT | Contrôler Debian 13, systemd, le FQDN en minuscules, l’IPv4 du proxy et la clé TLS root:0600. |
| Erreur GitHub ou pip | Vérifier le DNS, le filtrage sortant et les accès à GitHub, à son API et à PyPI depuis la VM. |
| Réponse 403 sur le backend | Vérifier l’adresse TCP source réellement vue par Nginx et la comparer à `PROXY_IP`. |
| Traefik renvoie 502 | Vérifier l’accès de Traefik au port 8443, la chaîne de confiance, le SAN du certificat et l’état d’écoute de Nginx. |
| Réponse 503 sur le backend | Examiner `upgrade.pending` et les journaux de déploiement. |
| Contrôle de santé en échec | Examiner séparément le Web, le worker, PostgreSQL, Redis et le test local de `/login/`. |
| Maintenance en échec et sauvegardes anciennes | Vérifier en priorité l’espace disque, PostgreSQL et l’état du dernier service de maintenance. Un échec en fin de tâche peut laisser un nouveau jeu de sauvegarde présent. |

```bash
sudo systemctl status netbox-managed-web netbox-managed-worker nginx postgresql redis-server
sudo nginx -t
sudo ss -lntp
sudo journalctl -u netbox-managed-web -u netbox-managed-worker -n 100
sudo tail -n 50 /var/log/nginx/netbox-error.log
sudo systemctl list-timers --all 'netbox-managed-*' 'apt-daily-upgrade.timer'
sudo readlink -f /opt/netbox-managed/current
```

## 7. Durcissement et points de validation

Le script applique des mesures inspirées des recommandations ANSSI pour GNU/Linux. Il utilise un compte de service sans shell, des unités systemd confinées, des secrets générés localement, un filtrage du backend par IPv4 source, la validation TLS de bout en bout avec Traefik correctement configuré, des journaux persistants et des mises à jour de sécurité. Les journaux d’accès Nginx omettent les paramètres de requête et les en-têtes. Ils restent soumis à la rotation Debian. La durée d’historique des journaux système dépend du volume, avec un plafond de 1 Gio. Une conformité à un référentiel ANSSI se démontre sur le SI déployé.

Pour l’exploitation, configurer dans Zabbix la disponibilité HTTPS via Traefik, l’échec des unités de maintenance, l’âge de la dernière archive correcte, l’espace libre et l’expiration des certificats frontal et backend. Centraliser les journaux d’administration selon la politique SSI. Avec Keycloak, privilégier les comptes nominatifs, le MFA et des rôles NetBox limités. Conserver un compte d’administration de secours sous procédure.

## Références

- [Installation NetBox](https://netbox.readthedocs.io/en/stable/installation/)
- [Montée de version NetBox](https://netbox.readthedocs.io/en/stable/installation/upgrading/)
- [Versions officielles NetBox](https://github.com/netbox-community/netbox/releases)
- [ANSSI · Recommandations de configuration d’un système GNU/Linux](https://messervices.cyber.gouv.fr/documents-guides/fr_np_linux_configuration-v2.0.pdf)
