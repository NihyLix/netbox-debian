# NetBox sur Debian 13 — version 2.1 en recette

**La validation sur infrastructure réelle reste ouverte.** Depuis la 2.0, suivre le [premier peuplement complet de NetBox](#premier-peuplement-complet-de-netbox). Pour une version plus ancienne, lire la [migration précédente](extensions/docs/migration-v2.md). Consulter le [journal des modifications](CHANGELOG.md) et les [résultats de la 2.1](extensions/docs/validation-21.md).

Le script installe NetBox en natif sur une VM dédiée. PostgreSQL, Redis, Gunicorn, le worker et Nginx dépendent de systemd. Le socle initial de cette révision est NetBox **4.7.7** avec contrôle du commit Git. Une relance conserve la version effectivement installée. Les commandes de mise à jour assurent la veille et la sélection des correctifs.

**Extensions facultatives sur une VM existante** — suivre le [tutoriel Proxbox et Discovery](#8-ajouter-proxbox-et-netbox-discovery). La recette complète en VM reste à faire. La sélection des versions, les interruptions et la restauration changent dès leur activation.

## Sommaire

- [1. Préparer la VM](#1-préparer-la-vm)
- [2. Installer et vérifier](#2-installer-et-vérifier)
- [3. Exploiter](#3-exploiter)
- [4. Restaurer après un incident](#4-restaurer-après-un-incident)
- [5. Comprendre le script](#5-comprendre-le-script)
- [6. Diagnostiquer](#6-diagnostiquer)
- [7. Durcissement et points de validation](#7-durcissement-et-points-de-validation)
- [8. Ajouter Proxbox et NetBox Discovery](#8-ajouter-proxbox-et-netbox-discovery)
- [9. Automatiser les inventaires et la surveillance](#9-automatiser-les-inventaires-et-la-surveillance)
- [Premier peuplement complet de NetBox](#premier-peuplement-complet-de-netbox)

## 1. Préparer la VM

Les exemples utilisent `192.0.2.20` pour la VM et `192.0.2.0/28` et `198.51.100.42` comme sources admin. Remplacer ces valeurs par celles de l’environnement.

| Source | Destination | Flux |
| --- | --- | --- |
| Réseau admin ou VPN admin autorisé | VM NetBox | HTTPS TCP 443 |
| Réseau d’administration | VM NetBox | SSH selon la politique du site |
| VM NetBox | Dépôts Debian, GitHub et PyPI | Téléchargements APT, Git et pip |
| VM NetBox | Résolveurs et source de temps autorisés | DNS et NTP selon le réseau |

Nginx termine directement le TLS sur la VM côté admin. Il sert les fichiers statiques et achemine les requêtes applicatives vers Gunicorn sur `127.0.0.1:8001`. NetBox dialogue avec PostgreSQL par socket Unix et Redis via `127.0.0.1:6379`.

### Prérequis

- Debian 13 minimal avec systemd, une IPv4 fixe, une résolution DNS fonctionnelle et un accès sortant aux dépôts Debian, à GitHub et à PyPI. Prévoir 2 vCPU, 4 à 8 Gio de RAM et 40 Gio de disque pour démarrer, puis ajuster selon l’inventaire et les sauvegardes.
- Sur le pare-feu, autoriser TCP 443 vers la VM depuis les réseaux admin et VPN admin concernés. Réserver SSH au réseau d’administration. Utiliser des adresses source distinctes des réseaux utilisateurs si un SNAT intervient. Le backend Web TCP 8001 reste en boucle locale. PostgreSQL utilise un socket Unix côté application et Redis reste en boucle locale avec la configuration Debian par défaut. Vérifier les écoutes avec `ss -lntp`.
- Récupérer [le dépôt public complet](https://github.com/NihyLix/netbox-debian), vérifier la révision retenue et protéger ses fichiers contre toute écriture par un compte non habilité. Conserver les données du site sous `/etc`. Pour les deux extensions, prévoir au moins 2 vCPU et les seuils de la section 8.4. Un point de départ pour la recette est de 4 vCPU, 8 Gio de RAM et 80 Gio de disque, à ajuster aux volumes réels, aux images et aux copies de reprise.

### Certificat HTTPS

Le script crée `/etc/netbox-tls` et choisit le certificat selon son contenu.

| État du dossier | Comportement |
| --- | --- |
| Absent ou vide | Génère un certificat autosigné valable 365 jours, avec un SAN IP ou DNS correspondant à `HOTE_NETBOX`. Le certificat et sa clé sont réutilisés aux relances. |
| Certificat et clé présents | Vérifie les fichiers PEM, la correspondance de la clé, les dates de validité, l’usage serveur et le SAN. Une chaîne signée doit être validée par une autorité de confiance du système. Un certificat autosigné valide est également accepté. |
| Dossier incomplet ou fichiers invalides | Arrête l’installation avec une erreur en conservant les fichiers. |

Pour fournir votre propre certificat avant l’installation, placer le certificat serveur suivi de ses intermédiaires dans `fullchain.pem` et sa clé privée sans mot de passe dans `privkey.pem`. Pour une autorité interne, installer sa racine dans le magasin de confiance du système avant de lancer le script.

```bash
sudo install -d -o root -g root -m 0700 /etc/netbox-tls
sudo install -o root -g root -m 0644 ./fullchain.pem /etc/netbox-tls/fullchain.pem
sudo install -o root -g root -m 0600 ./privkey.pem /etc/netbox-tls/privkey.pem
```

Pour valider HTTPS côté client, déployer l’autorité de confiance, ou le certificat public autosigné, sur les postes et sondes autorisés. Le renouvellement est à planifier avant expiration. Après remplacement du certificat et de la clé, relancer `install` avec les paramètres en vigueur pour les faire vérifier et recharger.

## 2. Installer et vérifier

Sur Debian 13 avec systemd, travailler avec un compte habilité. En session root, omettre `sudo`. Si le dépôt est transféré depuis un poste sûr, sauter le clonage.

```bash
sudo apt-get update
sudo apt-get install -y git ca-certificates iproute2
sudo git clone https://github.com/NihyLix/netbox-debian.git /opt/src/netbox-debian
cd /opt/src/netbox-debian
sudo git rev-parse HEAD
sudo bash netbox-debian.sh detect
sudo bash netbox-debian.sh check auto 192.0.2.0/28 198.51.100.42
sudo bash netbox-debian.sh dry-run auto 192.0.2.0/28 198.51.100.42
```

`detect` affiche l’OS, les interfaces, la route, les ports, les ressources, les unités, les marqueurs d’interruption, les SAN et les versions trouvées. Garder la sortie et le journal privés. `check` et `dry-run` acceptent les paramètres de `install` et font les contrôles locaux sans modification applicative. Ils exigent 2 processeurs, 4 Gio visibles et plus de 8 Gio libres sur `/opt`. Ils testent aussi le service natif s’il existe. La résolution des dépendances et la disponibilité des artefacts restent à vérifier à l’installation.

Depuis le dossier qui contient le script, adapter l’adresse de la VM et la liste des sources admin et exécuter les commandes dans l’ordre. Attendre la confirmation de la fin de chaque étape. Le premier lancement télécharge l’application, installe ses dépendances et prépare sa base.

```bash
sudo bash netbox-debian.sh install 192.0.2.20 192.0.2.0/28 198.51.100.42
sudo netbox-deploy admin
sudo netbox-deploy health
sudo netbox-deploy backup
systemctl list-timers 'netbox-managed-*' 'apt-daily-upgrade.timer'
```

### Paramètres de `install`

```bash
sudo bash netbox-debian.sh install [HOTE_NETBOX|auto] [SOURCE_ADMIN ...]
```

| Paramètre | Valeur attendue | Effet |
| --- | --- | --- |
| `HOTE_NETBOX` | L’IPv4 fixe de la VM, par exemple `192.0.2.20`, ou un FQDN interne en minuscules. Une seule identité, `auto` par défaut. | Fixe l’adresse à ouvrir en HTTPS, l’hôte accepté par Nginx et NetBox, et l’origine HTTPS autorisée pour les requêtes protégées par CSRF. Le certificat doit couvrir cette valeur avec un SAN IP ou DNS selon le cas. |
| `SOURCE_ADMIN` | Une IPv4 seule, par exemple `198.51.100.42`, ou un réseau IPv4 en notation CIDR, par exemple `192.0.2.0/28`. Sans argument, le script réutilise la liste enregistrée ou la demande au premier lancement interactif. Au moins une autorisation est obligatoire. | Ajoute une adresse ou un réseau à la liste des sources autorisées à accéder au Web sur TCP 443. Une IPv4 seule équivaut à un `/32`. Les préfixes vont de `/1` à `/32`. Pour un sous-réseau, indiquer son adresse réseau. |
| `[SOURCE_ADMIN ...]` | Sources supplémentaires facultatives, séparées par des espaces. | Autorise l’accès dès que l’IP source de la connexion correspond à une entrée. Si un équipement effectue du SNAT, utiliser la source observée par Nginx. Régler les sources SSH sur le pare-feu. |

En mode `auto`, l’ordre est l’identité conservée dans `site.env`, le FQDN local résolu vers une seule IPv4 de la VM, puis l’unique IPv4 globale admissible. Les interfaces techniques usuelles sont écartées. En cas d’ambiguïté, une saisie est demandée sur terminal et l’exécution sans interaction s’arrête. Une valeur fournie explicitement prime sur toute détection. Indiquer `auto` pour ne fournir que des sources après ce paramètre.

Pour changer les accès Web, relancer `install` avec la même valeur de `HOTE_NETBOX` et la **liste complète** souhaitée. Une source omise est retirée de la liste Nginx. Dans cet exemple, seul le poste `198.51.100.42` reste admis par Nginx.

```bash
sudo bash netbox-debian.sh install 192.0.2.20 198.51.100.42
```

Sur une installation existante, la relance réapplique la configuration gérée et vérifie l’instance. Elle conserve la version de NetBox, la base, les secrets et les paramètres applicatifs hors adresse d’accès. La commande `admin` de la procédure initiale sert à créer le premier compte, une fois NetBox en service.

### Passer d’un FQDN à une IPv4

Depuis la console ou une session SSH, relancer la version à jour du script avec l’IPv4 de la VM et la liste complète des sources autorisées.

```bash
sudo bash netbox-debian.sh install 192.0.2.20 192.0.2.0/28 198.51.100.42
```

Le script met à jour l’hôte et l’origine HTTPS autorisés, puis redémarre les services applicatifs. L’ancien FQDN cesse d’être accepté. Le certificat existant est réutilisé s’il couvre la nouvelle adresse. Si l’ancien certificat autosigné est reconnu comme celui du script, un nouveau certificat est généré avec le SAN IP et l’ancienne paire reste dans un dossier `/etc/netbox-tls.previous.*` réservé à root. Pour un certificat fourni par l’administrateur qui ne couvre pas l’IP, fournir une paire valide avant la relance.

Depuis un poste autorisé, ouvrir la nouvelle URL HTTPS et vérifier la confiance dans le certificat. En cas d’interruption pendant la bascule, relancer avec la même IPv4 et les mêmes sources.

### Vérifier depuis le réseau admin

Ouvrir `https://192.0.2.20` depuis un poste autorisé. Vérifier la confiance dans le certificat, la connexion et le chargement des ressources statiques. Depuis un réseau non autorisé, le pare-feu doit bloquer le flux ou Nginx répondre 403 si la requête atteint la VM. 

### Passer d’une installation derrière un proxy inverse à l’accès direct admin

1. Prévoir une fenêtre de bascule et conserver une session SSH ou console sur la VM. Faire une sauvegarde applicative. Conserver le FQDN et vérifier que le certificat actuel est accepté par les postes admin.
2. Préparer les règles du pare-feu pour TCP 443 vers la VM depuis les réseaux admin. Vérifier que le port est disponible sur la VM. Le CIDR donné au script doit correspondre à la source réellement vue par Nginx.
3. Copier la nouvelle version du script sur la VM, puis relancer `install` avec **le même FQDN** et les CIDR admin. Le script remplace l’ancienne configuration Nginx sur TCP 8443, ainsi que l’ancien paramètre d’IP de proxy dans `site.env`. Cette relance utilise la version de NetBox déjà installée, avec ses données et ses secrets. Prévoir une interruption du chemin historique.
4. Pointer le DNS admin vers la VM. Tester le nouveau chemin avant de retirer l’ancienne route du proxy inverse, l’éventuel enregistrement DNS côté utilisateurs et la règle du pare-feu vers TCP 8443.

Pour dissocier le test du changement DNS, exécuter depuis un poste admin avec la CA de confiance installée.

```bash
curl -fsS --resolve netbox.example.internal:443:192.0.2.20 \
  https://netbox.example.internal/login/ -o /dev/null
```

## 3. Exploiter

Les règles de cette section décrivent le déploiement natif. Avec les extensions activées, les commandes de mise à jour et les minuteurs suivent les [règles coordonnées](#810-exploiter-et-restaurer).

### Commandes disponibles

Sur la VM, utiliser `sudo netbox-deploy` après installation. L’aide s’affiche aussi depuis le fichier téléchargé, avec `bash netbox-debian.sh --help`. Les formes `help`, `-h` et `--help` sont équivalentes et accessibles sans privilèges. Sans argument, le script affiche également l’aide.

| Commande | Utilisation | Détail |
| --- | --- | --- |
| `sudo bash netbox-debian.sh install [HOTE_NETBOX|auto] [SOURCE_ADMIN ...]` | Première installation ou réapplication de la configuration. | Prépare Debian, installe NetBox et les services locaux, configure HTTPS et copie la commande dans `/usr/local/sbin/netbox-deploy`. Voir les [paramètres d’installation](#paramètres-de-install). |
| `sudo netbox-deploy admin` | Créer un compte d’administration local ou un compte de secours. | Lance la création interactive d’un superutilisateur Django. Saisir le mot de passe à l’invite. Le compte dispose des privilèges complets dans NetBox. |
| `sudo netbox-deploy health` | Vérifier l’instance après un changement ou pendant un diagnostic. | Vérifie les services Web et worker, PostgreSQL, Redis, la réponse HTTP 200 de la page de connexion sur Gunicorn et l’espace disque. Pour vérifier aussi le chemin Nginx, le certificat et le filtrage, tester l’URL HTTPS depuis un poste admis. |
| `sudo netbox-deploy backup` | Créer une sauvegarde à la demande avant une intervention. | Contrôle l’espace disque puis crée une sauvegarde à chaud dans `/var/backups/netbox-managed`. Le journal indique le chemin du jeu vérifié. Voir [sauvegardes et rétention](#sauvegardes-et-rétention). |
| `sudo netbox-deploy maintenance` | Lancer immédiatement les tâches quotidiennes. | Crée une sauvegarde, contrôle le certificat à 14 jours et l’état des services, efface les sessions expirées et purge les jeux arrivés à échéance selon la rétention de 30 jours. |
| `sudo netbox-deploy check-update` | Consulter la dernière version stable publiée. | Compare la version installée à la dernière version stable officielle sur GitHub, toutes branches confondues. Cette consultation laisse l’instance en service. |
| `sudo netbox-deploy update` | Appliquer le dernier correctif stable de la branche mineure installée. | Par exemple, depuis `v4.7.2`, recherche un correctif `v4.7.x` plus récent. Si une cible est retenue, effectue les contrôles préalables, arrête les services, crée une sauvegarde à froid, applique la migration et vérifie la reprise. Prévoir une interruption. |
| `sudo netbox-deploy upgrade vX.Y.Z` | Choisir le tag d’une version cible dans la majeure installée. | Remplacer `vX.Y.Z` par un tag stable réel, avec le préfixe `v`. Permet de changer de branche mineure, par exemple de `v4.7.x` vers un tag publié de la branche `v4.8.x`. La procédure effectue les mêmes opérations que `update`. Une version identique termine sans déploiement. Un retour arrière ou un changement de majeure est refusé. |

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

Sans extensions gérées, pour changer de branche mineure, lire les notes intermédiaires, tester la restauration et la montée de version sur une VM de recette, puis lancer `sudo netbox-deploy upgrade vX.Y.Z` avec le tag validé de la majeure 4. La fenêtre de mise à jour interrompt le service et les intégrations pendant la sauvegarde et la migration. Les extensions et dépendances Python locales demandent une validation distincte. Suspendre l’application automatique pendant ces travaux avec `sudo touch /etc/netbox-deploy/pause-auto-update` ou désactiver son minuteur. La commande `check-update` permet de connaître la dernière version stable.

Pour suspendre `update`, y compris un lancement manuel de cette commande, utiliser `sudo touch /etc/netbox-deploy/pause-auto-update`. Retirer le fichier avec `sudo rm /etc/netbox-deploy/pause-auto-update` pour réautoriser l’application des correctifs. Le marqueur permet toujours `check-update` et `upgrade`. Quand un correctif est disponible, un `update` suspendu peut apparaître en échec dans systemd. Pour suspendre uniquement la planification, utiliser `sudo systemctl disable --now netbox-managed-update.timer`. Réactiver avec `sudo systemctl enable --now netbox-managed-update.timer`. Une nouvelle exécution de `install` réactive les minuteurs gérés.

La maintenance quotidienne manquée peut s’exécuter au redémarrage grâce à `Persistent=true`. La fenêtre NetBox du dimanche utilise `Persistent=false`. Les services de maintenance et de mise à jour disposent chacun d’un délai systemd de 90 minutes.

### Conserver les plugins lors des mises à jour

Déclarer chaque distribution Python installée pour NetBox dans `/etc/netbox-deploy/local_requirements.txt`, à raison d’une exigence par ligne. Reprendre le nom et la version de distribution indiqués par l’auteur du plugin. Le nom importé dans `PLUGINS` peut différer du nom du paquet.

```bash
sudo /opt/netbox-managed/current/venv/bin/python -m pip list
sudoedit /etc/netbox-deploy/local_requirements.txt
sudoedit /etc/netbox-deploy/configuration.py
```

Dans le premier fichier, ajouter les exigences sous la forme `nom-du-paquet==X.Y.Z`, avec des versions testées. Dans `configuration.py`, conserver les plugins activés dans `PLUGINS` et leurs réglages dans `PLUGINS_CONFIG`. Si le plugin est déjà actif, ajouter simplement sa distribution au fichier d’exigences. Si un ancien fichier `local_requirements.txt` existe dans le déploiement courant, le script l’utilise tant que le fichier persistant n’existe pas. Le fichier persistant a priorité. Pour les références à des fichiers locaux, utiliser des chemins absolus lisibles par le compte de service.

Avant d’arrêter le service ou de migrer la base, `update` et `upgrade` reconstruisent l’environnement cible, installent les exigences locales sous les contraintes de la version cible, contrôlent les dépendances Python et chargent les plugins activés via `manage.py check`. Si un plugin actif a été installé uniquement dans l’ancien environnement et manque dans le nouveau, ou si NetBox rejette sa compatibilité déclarée, la mise à jour s’arrête à cette étape et l’instance active reste disponible. Consulter `journalctl -t netbox-deploy`, corriger les exigences puis relancer.

`check-update` compare les versions publiées. La vérification des plugins intervient lors de la préparation réelle d’une cible. Les contrôles préalables couvrent l’installation, les dépendances et le chargement. Les migrations propres aux plugins et leur comportement fonctionnel restent à valider sur une instance de recette. Une sauvegarde à froid précède les migrations.

### Sauvegardes et rétention

Les sauvegardes sont stockées dans `/var/backups/netbox-managed`. Chaque jeu contient un export PostgreSQL, l’archive des fichiers et secrets NetBox, la version et les empreintes SHA-256. La sauvegarde quotidienne est à chaud. En cas d’écriture simultanée d’une pièce jointe, prendre la sauvegarde à froid de la mise à jour comme référence de cohérence. Redis contient les caches et files de tâches. Ces files ne sont pas incluses dans le dump logique. Le certificat HTTPS et sa clé sont gérés à part. Restreindre l’accès aux archives, les répliquer hors VM et tester périodiquement une restauration. Programmer aussi une sauvegarde de la VM et vérifier qu’il englobe les disques applicatifs.

## 4. Restaurer après un incident

Pour une installation avec extensions, privilégier la [restauration coordonnée](extensions/docs/exploitation.md#restaurer-et-désinstaller). Une sauvegarde native seule ne contient ni le stockage Diode ni les secrets de Proxbox.

Faire un exercice sur une VM de recette isolée. La procédure ci-dessous concerne une mise à jour interrompue avec un jeu pré-migration disponible sur la VM d’origine. Pour une perte complète de la VM, repartir d’une restauration isolée de la VM et vérifier la cohérence du code, de la base, des fichiers NetBox et du TLS avant remise en réseau.

### Reprise automatique du socle

Si la migration native échoue après création du point de restauration, le script vérifie les empreintes, restaure le dump dans une autre base, permute les noms, remet le lien précédent et teste le service. Il conserve la base en échec sous `nb_failed_*`. Après une coupure, si `upgrade.pending` correspond à cette mise à jour native et aux fichiers `previous-release` et `previous-dump`, exécuter `sudo /usr/local/sbin/netbox-deploy recover`. Contrôler ensuite `health` et les données témoins. Sans jeu antérieur, notamment au premier déploiement, conserver les marqueurs et analyser le schéma avant toute reprise. Utiliser `extensions recover` pour une transaction des extensions.

### Identifier le jeu et restaurer dans une base de reprise

Le fichier `/var/lib/netbox-managed/upgrade.pending` indique l’ancienne version, la cible et le répertoire de sauvegarde. Nginx répond HTTP 503 aux clients admin autorisés tant que le fichier existe. Pendant la procédure, conserver ce fichier et contrôler les changements depuis la console ou SSH. Vérifier qu’aucune exécution manuelle ou planifiée de mise à jour n’est encore active avant d’arrêter les minuteurs et l’application.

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

Adapter `hote_netbox`. Faire le test local pendant que Nginx maintient le 503 sur l’accès HTTPS admin.

```bash
hote_netbox='192.0.2.20'  # Utiliser l’adresse donnée à install.
ln -sfn "/opt/netbox-managed/releases/$old_release" /opt/netbox-managed/.next
mv -Tf /opt/netbox-managed/.next /opt/netbox-managed/current
touch /run/netbox-deploy-allow-start
systemctl start netbox-managed-web netbox-managed-worker
systemctl is-active netbox-managed-web netbox-managed-worker
runuser -u netbox -- psql -X -d netbox -c 'SELECT 1;'
redis-cli -h 127.0.0.1 ping
curl -fsS -o /dev/null -w '%{http_code}\n' -H "Host: $hote_netbox" \
  -H 'X-Forwarded-Proto: https' http://127.0.0.1:8001/login/
```

Après obtention de HTTP 200 et validation des services, retirer l’autorisation temporaire puis le marqueur. Tester via l’adresse d’accès depuis le réseau admin, se connecter et vérifier quelques objets et pièces jointes. Réactiver uniquement les minuteurs qui étaient précédemment actifs. Si un test échoue avant l’ouverture, supprimer le fichier d’autorisation temporaire, arrêter les services et conserver le marqueur.

```bash
rm /run/netbox-deploy-allow-start /var/lib/netbox-managed/upgrade.pending
netbox-deploy health
systemctl start netbox-managed-maintenance.timer
# Réactiver la mise à jour lorsque la cause de l’échec est corrigée.
# systemctl start netbox-managed-update.timer
```

Le script conserve les versions déployées. Une nouvelle tentative sur un tag déjà présent utilise un autre répertoire. Ne retirer aucun répertoire référencé par `current`, une transaction ou une sauvegarde.

## 5. Comprendre le script

### Préparation et droits

| Bloc du script | Comportement |
| --- | --- |
| Démarrage | Bash arrête l’exécution sur une erreur non traitée, une variable absente ou un échec dans un pipeline. Le verrou `flock` sérialise les appels du script, avec une attente maximale de 120 secondes. Les exécutions manuelles écrivent aussi dans le journal sous le tag `netbox-deploy`. |
| Fonctions utilitaires | `usage` affiche l’aide, `log` horodate les messages et `die` termine en erreur. `as_user` et `as_pg` exécutent sous les comptes Linux `netbox` et `postgres`. `manage` utilise le Python du venv de la version visée pour lancer `manage.py`. `installed_release` lit le tag dans le marqueur de la version active. |
| `write_file` | Écrit dans un fichier temporaire au même emplacement, fixe groupe et permissions puis remplace le fichier si son contenu ou ses droits diffèrent. |
| `prepare_host` | Vérifie Debian 13 et systemd, puis prépare et vérifie le certificat HTTPS. Installe via APT Nginx, PostgreSQL, Redis, Python avec venv et dépendances de compilation, Git, curl, jq, OpenSSL, les mises à jour de sécurité et la synchronisation horaire. |
| Comptes et base | Crée si nécessaire le compte Linux `netbox` sans shell, le rôle PostgreSQL `netbox` sans droits d’administration et une base dont il est propriétaire. Retire le droit `CONNECT` à `PUBLIC` pour cette base et teste l’authentification locale depuis le compte de service. |
| `configure_services` | Génère les unités Web, worker, maintenance et mise à jour. Configure Nginx, désactive le site Nginx Debian par défaut s’il s’agit du lien standard, valide la syntaxe Nginx, recharge les services concernés et active les minuteurs. |
| `cleanup` | Nettoie les fichiers temporaires et tente de reprendre l’ancienne version. Si la restauration n’aboutit pas, l’accès reste fermé. |

### Fichiers et paramètres

| Chemin | Rôle |
| --- | --- |
| `/etc/netbox-deploy/site.env` | Adresse d’accès et liste des CIDR admin IPv4. Lecture réservée à root. `install` valide la syntaxe, applique l’adresse d’accès et la liste des sources. |
| `/etc/netbox-deploy/configuration.py` | Paramètres NetBox. Hôte autorisé (IPv4 ou FQDN), origine CSRF HTTPS, PostgreSQL local, Redis avec bases 0 pour les tâches et 1 pour le cache, connexion obligatoire, session de 8 h, cookies Secure, débogage désactivé, chemins de stockage et fuseau Europe/Paris. Lors d’un changement d’adresse, le script réécrit les deux paramètres d’accès gérés. |
| `/etc/netbox-deploy/secrets.py` | Contient la clé Django et le secret des jetons API, générés localement. Accessible à root et au groupe de service. À conserver avec les sauvegardes de l’instance. |
| `/etc/nginx/sites-available/netbox-managed` | HTTPS sur TCP 443, TLS 1.2/1.3, taille de requête limitée à 25 Mio, journaux séparés, service statique et proxy local vers Gunicorn. Nginx filtre selon l’adresse réelle de la connexion TCP et reconstruit les en-têtes transmis à Gunicorn à partir de cette adresse. |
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
2. `deploy` récupère le tag Git, journalise le commit et extrait une copie dans le répertoire de la cible. La configuration Python est raccordée par lien symbolique. Un répertoire cible existant reste intact.
3. Le script prépare le venv cible sous le compte de service et vérifie les dépendances locales et le chargement de la configuration. Il utilise le mode sans migration du script officiel lorsqu’il est disponible.
4. Si les contrôles aboutissent, le script arrête Web et worker sur une instance existante, crée la sauvegarde à froid, puis pose le marqueur de maintenance. Il migre le schéma, prépare notamment les fichiers statiques, rend le répertoire à root et bascule `current`.
5. Le script démarre les services avec l’autorisation temporaire, puis tente jusqu’à 25 contrôles de santé. Le marqueur disparaît après succès. En cas d’échec après gel, le script tente la reprise décrite en section 4.

### Sauvegarde et contrôles

- `backup` crée un dump PostgreSQL au format personnalisé et teste la lecture de son catalogue via `pg_restore --list`. Il vérifie la liste de l’archive compressée et calcule les empreintes des trois fichiers du jeu avant publication. Le suffixe du répertoire différencie deux jeux et son horodatage est en UTC. Ces contrôles vérifient la lisibilité et permettent une vérification d’intégrité. Le test de restauration est une opération distincte.
- `check_health` exige un worker et un service Web actifs, un `SELECT 1` avec le compte NetBox, la réponse Redis `PONG` et HTTP 200 sur `/login/` via Gunicorn. Vérifier séparément le chemin HTTPS depuis un poste admin et l’exécution effective d’une tâche de fond.
- `check_space` interrompt l’opération dès que l’utilisation atteint 85 % sur l’un des systèmes de fichiers hébergeant les sauvegardes, l’application, les données ou PostgreSQL.
- `maintenance` effectue d’abord la sauvegarde, puis contrôle le seuil de 14 jours du certificat et l’état de l’application. Si ces étapes passent, elle efface les sessions expirées, actualise les statistiques PostgreSQL et supprime les répertoires de sauvegarde correspondant à son motif et âgés d’au moins 30 jours. Elle signale `/run/reboot-required` s’il existe. La rotation et le signalement sont en fin de tâche.

## 6. Diagnostiquer

| Symptôme | Vérification |
| --- | --- |
| Installation refusée avant APT | Contrôler Debian 13, systemd, l’adresse d’accès et les sources admin. |
| Erreur GitHub ou pip | Vérifier le DNS, le filtrage sortant et les accès à GitHub, à son API et à PyPI depuis la VM. |
| Réponse HTTPS 403 | Vérifier l’adresse TCP source réellement vue par Nginx et la comparer aux CIDR admin configurés. |
| HTTPS inaccessible ou erreur de certificat | Vérifier le DNS interne, l’accès au port 443, l’écoute Nginx, le SAN et la confiance dans la CA depuis le poste admin. |
| Nginx renvoie 502 | Vérifier Gunicorn et son écoute locale sur TCP 8001. |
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

Le script applique des mesures inspirées des recommandations ANSSI pour GNU/Linux. Il utilise un compte de service sans shell, des unités systemd confinées, des secrets générés localement, un filtrage HTTPS par réseau IPv4 source, un certificat validé par les postes admin, des journaux persistants et des mises à jour de sécurité. Les journaux d’accès Nginx omettent les paramètres de requête et les en-têtes. Ils restent soumis à la rotation Debian. La durée d’historique des journaux système dépend du volume, avec un plafond de 1 Gio. Une conformité à un référentiel ANSSI se démontre sur le SI déployé.

Pour l’exploitation, superviser la disponibilité HTTPS depuis une sonde admin autorisée, l’échec des unités de maintenance, l’âge de la dernière archive correcte, l’espace libre et l’expiration du certificat HTTPS. Centraliser les journaux d’administration selon la politique SSI. Pour l’authentification, privilégier les comptes nominatifs, le MFA et des rôles NetBox limités. Conserver un compte d’administration de secours sous procédure.

## 8. Ajouter Proxbox et NetBox Discovery

Cette section concerne une VM Debian 13 **déjà installée par ce dépôt**, avec ou sans Topology Views 5.0.3. Ce plugin est conservé ou ajouté lors de la première activation. Un autre épinglage exige une qualification préalable. Les deux extensions sont indépendantes et facultatives. La commande native `install HOTE_NETBOX SOURCE_ADMIN…` conserve son comportement. Pour ajouter les extensions, récupérer le dépôt entier à la révision relue, avec le répertoire `extensions/`. Utiliser un emplacement de confiance contrôlé par root, par exemple `/opt/src/netbox-debian`, sans y déposer de secret.

**État de validation** — version de recette. Les contrôles Django, PostgreSQL, RQ, API et TLS ont été exercés en laboratoire. La recette complète nécessite encore une copie de la VM, un démon Docker et un cluster PVE 9 de test. Lire le [rapport détaillé](extensions/docs/validation.md) avant toute bascule. Prévoir une fenêtre d’interruption et un instantané restaurable hors VM. Aucun import, aucune découverte et aucune approbation automatique au premier lancement.

### 8.1. Rassembler les éléments

| Pour | Éléments à fournir |
| --- | --- |
| Les deux extensions | Nom ou IP NetBox et ACL déjà inscrits par le script natif, conservés. Une chaîne de confiance PEM si les autorités internes manquent au système. Un accès root à la VM. |
| Proxbox | Un seul FQDN ou une IPv4 de gestion avec SAN, la CA, un opérateur NetBox habilité et un jeton PVE séparé. Le nom, les membres, les droits et le nombre de nœuds sont lus par API. |
| Import | Un cluster de destination existant. Prévoir les ID des associations déjà connues, les préfixes à inventorier et leurs VRF. Les VMID ne sont plus obligatoires en mode intégral. |
| Discovery | Un sous-réseau de pont libre, les cibles autorisées et, uniquement pour les modes utilisés, un compte SNMPv3 authPriv ou SSH de lecture et les clés d’hôtes vérifiées. |

Sur la VM, contrôler d’abord l’installation. Une erreur sur la commande native doit être résolue avant l’ajout. Pour empêcher une mise à jour pendant la qualification, conserver le marqueur de pause si celui-ci existe déjà.

```bash
cd /opt/src/netbox-debian
sudo /usr/local/sbin/netbox-deploy health
sudo /usr/local/sbin/netbox-deploy backup
sudo touch /etc/netbox-deploy/pause-auto-update
sudo bash netbox-debian.sh extensions --help
```

Le suivi détaillé des [versions, comptes, flux et autorisations](extensions/docs/exploitation.md) fait partie de la procédure. En particulier, le cluster doit déjà exister. Un seul candidat de même nom peut être proposé dans la prévisualisation. En cas d’ambiguïté ou de nom différent, fixer son ID explicitement.

### 8.2. Préparer le seul jeton externe

Ignorer cette étape pour Discovery seul. Copier `extensions/bin/prepare-proxmox` sur **un seul** nœud du cluster. Le script utilise `pveum`, `jq` et `flock` en root. Il modifie uniquement le contrôle d’accès initial. L’inventaire ultérieur ne fait que des lectures sur PVE.

```bash
sudo bash prepare-proxmox --dry-run
sudo bash prepare-proxmox
```

| Option | Effet |
| --- | --- |
| `--user USER@pve` | Compte dédié. Valeur initiale `netbox-inventory@pve`. |
| `--token NOM` | Identifiant court du jeton, initialement `inventory`. |
| `--role NOM` | Nom du rôle à créer ou vérifier, initialement `NetBoxInventoryRead`. |
| `--output CHEMIN` | Fichier privé recevant la valeur unique du jeton, par défaut `/root/netbox-inventory.secret`. Dossier absolu root en 0700. |
| `--sdn` | Ajoute `SDN.Audit` si le site utilise `sdn = true`. Désactivé par défaut. Choisir un rôle distinct si le rôle existant ne correspond pas. |
| `--no-guest-agent` | Omet `VM.GuestAgent.Audit`. Limite la remontée des IP QEMU aux informations statiques disponibles. |
| `--dry-run` | Lit la version, les comptes et les rôles. Aucune création de compte, ACL ou jeton. |
| `-h`, `--help` | Affiche l’aide. |

Un rôle homonyme divergent, un jeton sans séparation ou un secret local perdu provoquent un refus. Le script ne régénère aucun secret existant. Conserver le secret dans le coffre du site. Transmettre à la VM **la valeur seule**, sans le préfixe `PVEAPIToken=`, par le canal d’administration protégé. Ne la placer ni dans une commande, ni dans Git, ni dans un ticket. L’autre possibilité est de fournir un jeton déjà créé avec les mêmes droits. Aucun jeton NetBox à copier.

### 8.3. Choisir la configuration

**Par dialogue**, lancer depuis le dépôt complet.

```bash
sudo bash netbox-debian.sh extensions init
sudoedit /etc/netbox-integrations/site.toml
```

Choisir `proxbox`, `discovery` ou `all`. La saisie du secret PVE est masquée. `init` conserve un fichier existant et s’arrête si celui-ci est déjà présent. Le dépôt fournit désormais la sous-commande `extensions` au lanceur natif. Continuer avec le chemin absolu `/usr/local/sbin/netbox-deploy`.

**Sans interaction**, préparer les fichiers par gestion de configuration. L’exemple ci-dessous suppose que le secret a été transféré sous `/root/pve.secret` sur la VM. Omettre sa copie pour Discovery seul. Installer le modèle une seule fois et adapter les valeurs avant toute commande. Un gestionnaire de secrets peut écrire directement les fichiers aux emplacements finaux.

```bash
sudo install -d -m 0700 /etc/netbox-integrations
sudo install -m 0600 extensions/config/site.example.toml /etc/netbox-integrations/site.toml
sudo install -m 0600 /root/pve.secret /etc/netbox-integrations/pve.secret
sudoedit /etc/netbox-integrations/site.toml
sudo bash netbox-debian.sh extensions check
sudo bash netbox-debian.sh extensions dry-run
sudo bash netbox-debian.sh extensions install
```

Le lanceur s’installe depuis le dépôt lors de `init`, `install` ou `configure`. Pour distribuer ultérieurement une révision du gestionnaire, revoir les différences et lancer `sudo bash netbox-debian.sh extensions configure` depuis cette révision. Les versions sont rangées sous `/opt/netbox-integrations/releases/`. Les commandes de contrôle seules n’installent aucun fichier.

### 8.4. Comprendre chaque variable de site.toml

Partir du [modèle](extensions/config/site.example.toml). Les sections `[guests]`, `[nodes]`, `[vrfs]`, `[sync]` et `[timers]` peuvent être omises. Le format est TOML, sans exécution de code shell. Les listes d’ID sont des entiers. Mettre les chaînes entre guillemets. Les fichiers de secrets doivent être réguliers, appartenir à root et être en 0600 ou 0400.

| Variable | Rôle et valeur initiale |
| --- | --- |
| `proxbox`, `discovery_enabled` | Booléens indépendants. `true` pour les deux dans le modèle. Sélectionner au moins un module. Sans extension, ne lancer aucune sous-commande de cette section. |
| `operator` | Compte NetBox existant autorisé pour les données sensibles Proxbox et la gestion des destinations. Remplacer `admin` par l’identité habilitée. Aucune élévation de droits. |
| `pve_host` | Nom DNS en minuscules résolu en une IPv4 ou IPv4 unique. Sans schéma ni port. Une IP littérale nécessite un objet IPAM unique déjà présent. |
| `pve_user`, `pve_token_name` | Identité PVE et nom court choisis à l’étape 8.2. |
| `pve_secret_file` | Chemin absolu du fichier contenant la seule valeur PVE. Défaut `/etc/netbox-integrations/pve.secret`. |
| `trust_file` | Chaîne des autorités approuvées au format PEM. Défaut `/etc/ssl/certs/ca-certificates.crt`. Ajouter la CA PVE par la procédure du site ou fournir un faisceau distinct incluant les CA nécessaires. |
| `cluster_name`, `expected_nodes` | `""` et `0` activent la détection. Fournir un nom exact ou un nombre positif pour imposer un contrôle supplémentaire. Tous les membres doivent être en ligne et le cluster doit avoir le quorum. |
| `netbox_cluster_id` | `0` propose l’unique cluster NetBox de même nom, sans distinction de casse. Un ID entier positif désigne explicitement la destination. L’ID entre dans le plan à approuver. |
| `pve_tls` | `"strict"` par défaut. `"legacy-ca"` autorise l’exception ciblée de la section 9.1. |
| `pve_ca_file`, `pve_ca_sha256` | En compatibilité, un seul PEM sous contrôle root, par défaut `/etc/netbox-integrations/pve-ca.pem` et l’empreinte SHA-256 DER en minuscules, vide initialement. |
| `sdn` | `false` par défaut. `true` exige `SDN.Audit` et lit les zones et réseaux virtuels actifs pour enrichir les observations. |
| `adaptive_patches` | `true` autorise la qualification des correctifs 4.7.x à dépendances identiques. `false` limite la sélection aux verrous déjà acquis. Voir 9.4. |
| `[nodes]` | Vide par défaut. Associer un nom de nœud à un ID entier positif d’équipement membre du cluster NetBox. Un même ID ne peut représenter deux nœuds. |
| `bridge_subnet` | Pont IPv4 privé dédié, de /24 à /28, initialement `172.30.96.0/27`. Vérifier également les réseaux distants et VPN. Choisir avant l’installation. |
| `min_free_gib`, `min_ram_gib` | Seuils locaux de 12 Gio libres par volume vérifié et 6 Gio de mémoire détectée. Minimum de 2 CPU et occupation inférieure à 85 %. Dimensionner pour les copies et l’historique réel. |
| `[guests]` | Vide par défaut. En manuel, chaque VMID entre guillemets sélectionne un invité. Dans les autres modes, cette table précise ses associations. Valeur positive pour un ID NetBox connu, `0` pour permettre une création après contrôle. |
| `[vrfs]` | Une clé CIDR par préfixe. Plus long préfixe prioritaire. `0` pour la table globale, sinon ID de VRF existante. Un réseau absent est signalé et ignoré. |
| `discovery.allowed` | Liste de préfixes IPv4 autorisés. Vide par défaut. |
| `discovery.exclude` | Liste vide par défaut. Préfixes ou hôtes IPv4 soustraits de chaque politique. |
| `discovery.ip_minutes`, `snmp_minutes`, `ssh_minutes` | Entiers dans `[discovery]`, `0` par défaut pour une exécution ponctuelle. Voir les fréquences autorisées en 9.3. |
| `discovery.ip` | Cibles IPv4 ou CIDR pour l’observation ICMP. Vide initialement. |
| `discovery.snmp`, `discovery.ssh` | Listes initialement vides d’IPv4 individuelles, sans masque. Limite cumulée de 4 096 adresses, y compris les recouvrements entre politiques. |
| `discovery.ssh_driver` | Pilote NAPALM `ios` dans ce modèle. Les autres pilotes sont refusés tant que leurs options de confiance ne sont pas vérifiées. |
| `discovery.known_hosts_file` | Fichier OpenSSH sous contrôle root, par défaut `/etc/netbox-integrations/known_hosts`. Vérifier les clés hors bande. |
| `discovery.credentials_file` | Fichier JSON privé, par défaut `/etc/netbox-integrations/discovery.json`. `snmp_user`, `snmp_auth`, `snmp_priv` sont le nom SNMP et les deux phrases secrètes SHA256 et AES. `ssh_user` et `ssh_password` correspondent au compte de lecture SSH. Remplir uniquement les modes sélectionnés. |

### 8.5. HTTPS

L’interface d’administration conserve le mécanisme de la [section 1](#certificat-https). Si `/etc/netbox-tls` est vide lors de l’installation native, le script génère un certificat autosigné avec le SAN de l’hôte. Pour une chaîne reconnue, déposer `fullchain.pem` et `privkey.pem` aux droits indiqués dans cette section et relancer l’installation native avec **les mêmes sources admin**. Une modification du nom public exige ensuite `extensions configure` et une nouvelle revue du site.

Pour les communications internes, la VM génère une autorité locale autosignée et des certificats distincts. La clé de cette autorité reste dans `/etc/netbox-integrations/tls/ca`. La confiance est limitée aux processus concernés. Pour utiliser sa propre PKI, créer les sous-dossiers souhaités dans `/etc/netbox-integrations/certificates/` et fournir dans chacun `fullchain.pem` et `privkey.pem`. Un dossier non vide incomplet est refusé. Ajouter la CA à `trust_file` avant `configure`. Les SAN requis sont détaillés dans la [matrice TLS](extensions/docs/exploitation.md#certificats). Ces noms internes nécessitent généralement une autorité privée.

### 8.6. Installer et approuver

Après une initialisation interactive, exécuter les commandes suivantes. En mode fichier, reprendre après le premier `install` de l’étape 8.3.

```bash
sudo /usr/local/sbin/netbox-deploy extensions check
sudo /usr/local/sbin/netbox-deploy extensions dry-run
sudo /usr/local/sbin/netbox-deploy extensions install
```

Si Proxbox est sélectionné, le premier passage doit normalement rendre **le code 3**, avec `targets.review.json`. L’identifiant public du jeton NetBox v2 vient d’être généré. Il entre dans l’empreinte. Une nouvelle VM ne peut donc pas réutiliser aveuglément le fichier d’une autre instance.

```bash
sudo cat /etc/netbox-integrations/targets.review.json
```

Vérifier indépendamment l’opérateur, le site, chaque nom ou IP, la résolution PVE, les ports, la validation TLS, le nom du jeton et l’identité NetBox. Comparer les empreintes avec la revue approuvée. Le document ne contient aucune valeur de jeton. **Après décision de l’administrateur**, déposer le JSON approuvé dans `/etc/netbox-integrations/targets.approved.json`. En automatisation, faire publier ce fichier par la chaîne d’approbation. Ne jamais enchaîner sa copie systématique à la génération.

```bash
sudo install -o root -g root -m 0600 /root/targets.approved.json /etc/netbox-integrations/targets.approved.json
sudo /usr/local/sbin/netbox-deploy extensions configure
sudo /usr/local/sbin/netbox-deploy extensions health
```

La VM émet et révoque un jeton v2 temporaire pour les actions autorisées. Le jeton permanent de service reste en lecture seule. La commande interroge les destinations enregistrées dans le backend et sa sonde NetBox. Une erreur d’approbation ou d’authentification bloque la synchronisation. Une approbation locale retirée interdit les nouvelles opérations du gestionnaire. Pour révoquer une autorisation déjà enregistrée, arrêter le service et révoquer le jeton concerné. Supprimer le JSON seul n’annule pas une autorisation côté plugin.

### 8.7. Première synchronisation contrôlée

Ce parcours et la section 9.2 décrivent le mode historique. Pour les lots sélectifs et les disques, utiliser directement le [parcours 2.1](#premier-peuplement-complet-de-netbox).

En mode manuel par défaut, modifier les sections existantes du TOML. Pour intégrer le cluster entier, suivre directement la [section 9](#9-automatiser-les-inventaires-et-la-surveillance). Exemple fictif avec un invité à créer, un objet existant et deux domaines d’adressage.

```toml
[guests]
"100" = 0
"101" = 352

[vrfs]
"192.0.2.0/24" = 0
"198.51.100.0/24" = 17
```

Arrêter Orb s’il fonctionne, prévoir la brève interruption de la sauvegarde et vérifier la reprise avant la prévisualisation.

```bash
sudo /usr/local/sbin/netbox-deploy extensions backup
sudo /usr/local/sbin/netbox-deploy extensions health
sudo /usr/local/sbin/netbox-deploy extensions sync-preview
```

Examiner `guests`, `warnings`, `changes` et `conflicts`. Corriger chaque ambiguïté à la source. Une opération `vminterface` comprend sa MAC. Un `skip` n’est jamais écrit. En mode manuel, les VMID absents de `guests` sont ignorés. Les modifications de `guests` et `vrfs` sont relues à chaque plan sans reconstruire les services.

Après validation, remplacer `EMPREINTE_DU_PLAN` par la valeur de `digest`. Le plan expire au bout de 15 minutes.

```bash
sudo /usr/local/sbin/netbox-deploy extensions sync EMPREINTE_DU_PLAN
sudo /usr/local/sbin/netbox-deploy extensions sync-preview
```

Le second plan doit être sans création si la source est inchangée. Le calcul relit PVE puis NetBox. Un changement du lot ou un conflit bloque la transaction. L’ORM local crée les VM et LXC sous forme de VM NetBox, leurs interfaces, MAC et IP manquantes. La section 9.2 détaille les seules mises à jour autorisées. Il n’appelle pas le « Full Update » général de Proxbox. L’empreinte ne prédit ni les règles de validation personnalisées, ni les effets des webhooks. Aucune adresse observée par ICMP n’est associée à une VM sur la seule foi d’une réponse réseau.

### 8.8. Lancer Discovery à la demande

Renseigner uniquement les cibles du périmètre autorisé. Adapter les tableaux existants sous `[discovery]`.

```toml
allowed = ["192.0.2.0/28"]
ip = ["192.0.2.1/32"]
snmp = []
ssh = []
```

Si SNMP ou SSH est utilisé, partir du [modèle privé](extensions/config/discovery.example.json) et renseigner les identifiants en dehors du dépôt. Les permissions de lecture se définissent aussi sur les équipements. SSH exige des clés d’hôte déjà authentifiées.

```bash
sudo /usr/local/sbin/netbox-deploy extensions configure
sudo /usr/local/sbin/netbox-deploy extensions discovery-start
sudo /usr/local/sbin/netbox-deploy extensions discovery-report
sudo /usr/local/sbin/netbox-deploy extensions discovery-stop
```

Orb est isolé dans un profil Compose sans redémarrage. Le démarrage contrôle le processus. La preuve fonctionnelle est une **nouvelle observation attendue** dans le rapport, corrélée à la cible et à l’heure. Les écarts Diode restent en attente. L’application automatique est désactivée et le relais interdit les routes d’application. Le rapport n’est pas une autorisation d’écrire. Les interfaces et relations disponibles dépendent des pilotes et des données publiées par l’équipement. Aucun câble n’est créé à partir d’une déduction.

### 8.9. Référence des commandes

Utiliser le préfixe `sudo /usr/local/sbin/netbox-deploy extensions`. `-h` ou `--help` affiche les commandes ou l’aide de la sous-commande. Les chemins et secrets se configurent par fichiers, sans option en ligne de commande.

| Commande | Effet |
| --- | --- |
| `init` | Dialogue initial, saisie PVE masquée, création des fichiers privés. |
| `check` | Vérifie le déploiement, les paquets, les services, le Host, PostgreSQL, Redis, les versions, les seuils, les routes, les certificats et les accès HTTPS de téléchargement. |
| `dry-run` | Rejoue les lectures de `check` et présente les étapes et versions. Aucune installation ni migration. Le verrou et les journaux restent actifs. |
| `install`, `configure` | Appliquent l’état demandé. Si identique, contrôlent les services et reprennent une approbation incomplète. Une reconstruction interrompt le service. |
| `status` | État systemd, Orb, fichier d’approbation, transaction et cinq dernières archives. |
| `health` | Contrôle de dérive, registre Django, worker RQ, HTTP, TLS et API actives. Planifié toutes les heures par défaut. |
| `diagnose` | Détaille les contrôles indépendants et regroupe les échecs. |
| `discovery-start`, `discovery-stop` | Démarrent ou arrêtent explicitement Orb. L’arrêt reste accessible si le fichier de site est invalide. |
| `discovery-report` | Lit les écarts Diode paginés sans appliquer de changeset. |
| `sync-preview`, `sync SHA256` | Préparent puis appliquent le lot Proxmox contrôlé. Archive coordonnée de moins de 36 h exigée avant écriture. |
| `sync-authorize POLICY` | Enregistre la politique relue et arme le minuteur. |
| `sync-auto` | Exécute immédiatement un cycle déjà autorisé, utilisé par le service planifié. |
| `sync-revoke` | Retire l’autorisation périodique et désactive le minuteur. |
| `versions` | Dépendances locales, registre de plugins, services de données, images configurées et versions APT en JSON. |
| `metrics` | Résumé JSON des services, certificats, opérations, sauvegardes et synchronisations. |
| `backup` | Fige les services et crée un jeu complet vérifié. Affiche l’identifiant UTC. |
| `maintenance` | Ajoute une sauvegarde à froid, la rétention et les contrôles fonctionnels à la maintenance native. |
| `check-update` | Interroge PyPI et les tags GitHub. Indique la cible maximale admise. Aucun paquet installé. |
| `update` | Applique uniquement une version autorisée de la même branche mineure, sauf marqueur de pause. |
| `upgrade v4.7.7` | Cible explicite de la matrice. Une version hors matrice, inférieure ou d’une autre branche est refusée. |
| `recover` | Reprend un gel interrompu ou restaure le dernier point transactionnel selon le marqueur. |
| `rollback ID --confirm` | Vérifie le jeu, sauvegarde l’état courant puis restaure toute la base et les fichiers associés. Les changements postérieurs à l’archive disparaissent de la base active. |
| `uninstall --confirm` | Retire les deux extensions gérées et leurs unités avec sauvegarde. Conserve NetBox, les autres plugins, les tables et les données de reprise. |

Codes de retour usuels — `0` pour une opération réussie, `1` en cas d’erreur, `2` pour une syntaxe invalide, `3` pour une revue nécessaire, `4` pour des conflits ou absences. En mode automatique, des invités sans conflit peuvent avoir été validés malgré le code 4. Les signaux et erreurs système peuvent produire d’autres codes.

### 8.10. Exploiter et restaurer

Par défaut, la maintenance de 01 h 45 enchaîne une sauvegarde **à froid** des extensions. Prévoir une interruption quotidienne. La maintenance arrête Orb actif et ne reprend après les contrôles que les politiques périodiques déjà en cours. Le dimanche à 03 h 15, le service de mise à jour appelle le gestionnaire coordonné. Le lanceur redirige également `check-update`, `update` et `upgrade` lorsque les extensions sont installées. Conserver la pause tant que la recette du site n’est pas signée.

```bash
sudo journalctl -t netbox-integrations --since today
sudo journalctl -u 'netbox-integrations-*' -u 'netbox-managed-*' --since today
sudo /usr/local/sbin/netbox-deploy extensions status
sudo /usr/local/sbin/netbox-deploy extensions diagnose
```

Avant une restauration, un retrait ou une reprise, suivre [la procédure détaillée](extensions/docs/exploitation.md#restaurer-et-désinstaller). Les copies locales contiennent des secrets. Prévoir la réplication protégée hors VM. Ne jamais publier un rendu Compose, une inspection Docker, une base SQLite ou un journal brut de service dans un ticket.

- [Matrice, permissions, dépannage et restauration](extensions/docs/exploitation.md)
- [Rapport de validation technique et recette restante](extensions/docs/validation.md)


## 9. Automatiser les inventaires et la surveillance

### 9.1. Gérer la confiance PVE sous Python 3.13

Commencer avec `pve_tls = "strict"`. Privilégier un certificat serveur dont le SAN couvre exactement `pve_host` et une chaîne X.509 conforme, avec `basicConstraints` et `keyUsage` de CA appropriés, notamment `keyCertSign`. Ajouter les autorités nécessaires au faisceau `trust_file`. Un succès depuis un autre client ne garantit pas le même résultat avec Python.

Si le diagnostic indique précisément **X.509 92**, obtenir l’autorité du cluster par un canal authentifié. Comparer son empreinte avec une valeur de référence obtenue indépendamment. Le calcul local seul ne constitue jamais une validation.

```bash
sudo install -o root -g root -m 0600 /root/pve-ca.pem /etc/netbox-integrations/pve-ca.pem
sudo openssl x509 -in /etc/netbox-integrations/pve-ca.pem -noout -subject -issuer -dates
sudo openssl x509 -in /etc/netbox-integrations/pve-ca.pem -outform DER | sha256sum
sudoedit /etc/netbox-integrations/site.toml
```

Modifier **les clés globales existantes**, avant toute section TOML. Renseigner `pve_tls = "legacy-ca"`, `pve_ca_file` et `pve_ca_sha256` avec les 64 caractères hexadécimaux approuvés. Relancer `extensions check` et `extensions configure`. Valider à nouveau le fichier de destinations selon 8.6. Une chaîne, une empreinte, une adresse résolue ou une destination inattendue doit être examinée.

La sonde et les lectures du gestionnaire utilisent uniquement cette CA pour la destination configurée sur TCP 8006. Le processus du SDK reçoit sa règle après validation du document de destinations. Chaque nouveau contexte teste d’abord la vérification stricte. Seule l’erreur 92 permet de retirer le drapeau `VERIFY_X509_STRICT` sur ce contexte. Le nom, la chaîne et les dates restent vérifiés. Ce mode assouplit aussi d’autres exigences du profil strict pour cette seule CA. Le réserver à la transition. Une fois la CA remplacée, repasser à `strict`, reconfigurer et revoir les empreintes.

### 9.2. Passer de la prévisualisation à l’inventaire périodique

Un seul endpoint de gestion sert le cluster entier. La lecture directe et la lecture via Proxbox doivent remonter le même ensemble d’identifiants. Si un nœud manque, que le quorum est perdu ou que les autorisations sont excessives, le cycle échoue avant écriture. Une ACL PVE qui masquerait des ressources aux **deux** lecteurs nécessite une comparaison indépendante avec le décompte administrateur lors de la recette.

Dans `/etc/netbox-integrations/site.toml`, remplacer la section existante par la sélection voulue. L’exemple couvre les VM et LXC hors modèles, avec trois exclusions fictives. Retirer ces exclusions pour inclure tous les invités éligibles.

```toml
[sync]
enabled = true
mode = "all"
every_minutes = 5
exclude_ids = [901]
exclude_ranges = ["950-959"]
exclude_tags = ["hors-inventaire"]

[nodes]
"node-a" = 121
"node-b" = 122

[vrfs]
"192.0.2.0/24" = 0
"2001:db8:20::/64" = 17
```

Supprimer les exemples de `[nodes]` sans correspondances certaines. Adapter `[vrfs]` avant de demander l’import des adresses. Une VM existante requiert une association explicite, par exemple `"201" = 352` dans `[guests]`. Un nom identique seul produit un conflit. Ne pas recopier une section TOML deux fois.

| Option sous `[sync]` | Définition |
| --- | --- |
| `enabled` | Booléen, `false` par défaut. `true` exige Proxbox et une politique approuvée. |
| `mode` | `"manual"` si désactivé et non renseigné, `"all"` si activé et non renseigné. `"list"` et `"ranges"` limitent les deux types de cycle. Le mode `manual` lit `[guests]` et exige `enabled = false`. Un mode explicite avec `enabled = false` permet une prévisualisation et un import ponctuel sur ce périmètre. |
| `every_minutes` | Entier de 1 à 1 440, défaut 5. Délai après activation puis après la fin du cycle précédent. |
| `ids` | Entiers positifs jusqu’à 9 chiffres, `[]` par défaut. Obligatoire et non vide en mode `list`, par exemple `[210, 220]`. |
| `ranges` | Plages inclusives de VMID, `[]` par défaut. Obligatoire et non vide en mode `ranges`, par exemple `["210-229", "310-319"]`. |
| `exclude_ids`, `exclude_ranges` | Listes vides par défaut. Mêmes formats que les inclusions. Les exclusions priment, y compris sur une association explicite. |
| `exclude_tags` | Liste vide par défaut. Un tag exact suffit à exclure un invité. Utiliser les tags PVE tels qu’ils apparaissent dans la réponse API. |

Après avoir rendu le service opérationnel et arrêté Orb, créer une sauvegarde coordonnée en fenêtre de maintenance. Utiliser une archive récente existante si elle couvre déjà l’installation. Le plan retourné contient deux valeurs distinctes. Conserver cette sortie dans le périmètre d’administration.

```bash
sudo /usr/local/sbin/netbox-deploy extensions configure
sudo /usr/local/sbin/netbox-deploy extensions backup
sudo /usr/local/sbin/netbox-deploy extensions health
sudo /usr/local/sbin/netbox-deploy extensions sync-preview
```

1. Vérifier `cluster`, `cluster_name`, `members`, `detected`, les associations, les VRF, les avertissements par invité, les absents et les conflits. En cas d’écart, corriger la configuration et refaire la prévisualisation.
2. Pour **un seul lot**, utiliser `sync EMPREINTE_DU_PLAN` avec `digest`. La transaction manuelle est indivisible. Le lot et les données de référence sont recalculés.
3. Pour **les cycles futurs**, utiliser la valeur `policy` avec la commande ci-dessous dans les 15 minutes. Cette autorisation couvre aussi les nouvelles VM qui répondront aux critères. Aucun nouvel accord n’est demandé à chaque cycle. La liste des invités courants ne fait pas partie de cette empreinte.
4. Vérifier le premier lancement puis le second, les compteurs, l’absence de création répétée et les objets témoins.

```bash
sudo /usr/local/sbin/netbox-deploy extensions sync-authorize EMPREINTE_DE_POLITIQUE
sudo systemctl list-timers --all netbox-integrations-sync.timer
sudo journalctl -u netbox-integrations-sync.service --since today
sudo /usr/local/sbin/netbox-deploy extensions metrics
```

La politique est liée aux cibles, au cluster et à ses membres, aux privilèges, aux associations et aux réglages de synchronisation. Une modification nécessite une nouvelle revue. Pour arrêter durablement les cycles, lancer `extensions sync-revoke` puis passer `enabled` à `false` et appliquer `extensions configure`. Pour suspendre toutes les écritures d’inventaire sans perdre l’approbation, créer `/etc/netbox-integrations/pause-sync` avec `sudo touch`. Son retrait réautorise les cycles. Aucune commande ne peut annuler les écritures déjà validées.

Chaque cycle exige une archive coordonnée vérifiée, prise après activation des extensions et datant de moins de 36 heures. Les empreintes sont recalculées au premier usage, au moindre changement des métadonnées des fichiers et au plus tard chaque jour. Les restaurations vérifient toujours le contenu complet. Les cycles n’arrêtent aucun service pour sauvegarder. La restauration d’une archive antérieure peut faire perdre les modifications intervenues depuis sa création.

**Propriété des objets**

- `pve-inventory` identifie le cluster et le VMID. `pve-state` signe l’ID NetBox, la génération de l’invité, le nœud et les dernières valeurs appliquées dans les commentaires de chaque nouvelle VM. Préserver ces marqueurs et la clé secrète Django. Une ancienne association explicite permet d’ajouter des données manquantes sans prise en charge des champs déjà renseignés.
- Seules les valeurs détenues et inchangées depuis le dernier passage peuvent évoluer. Sont concernés le nom, les vCPU, la mémoire, l’état et le rattachement au matériel si `[nodes]` est renseigné. Une modification humaine de ressource met fin à sa gestion. Un changement manuel d’identité provoque un conflit. Les descriptions, champs personnalisés, câbles et autres objets manuels restent en place.
- Les IP sont issues de la configuration courante LXC, de la configuration QEMU ou de l’agent invité avec correspondance MAC. Une collision de MAC, une IP déjà attribuée ailleurs, une identité divergente ou une interface sans MAC concordante bloquent l’invité. Les masques existants ne sont pas corrigés automatiquement. Les bridges, tags, trunks, informations SDN et le disque racine restent des observations du plan. Aucune déduction de câblage, de VRF, de VLAN ou de capacité disque totale.
- Les opérations automatiques isolent les conflits par invité en transaction. Une panne globale interrompt le lot. Le registre local `/var/lib/netbox-integrations/seen-*.json` retient les identités inventoriées, les ID NetBox et les disparitions. Une réapparition ou une génération différente exige une réconciliation humaine. L’absence de marqueur fiable, le clonage de toutes les identités, une suppression entre deux relevés ou une panne entre le commit SQL et le registre restent des limites. Comparer les sources et préserver les deux états. Aucune suppression, réaffectation d’IP ou écriture PVE automatique.

### 9.3. Planifier Discovery

Définir `allowed` et `exclude` avant les cibles. Les exclusions sont soustraites des CIDR puis le périmètre est contrôlé. Exemple fictif à adapter uniquement à un réseau dont la découverte est autorisée.

```toml
[discovery]
allowed = ["192.0.2.0/28"]
exclude = ["192.0.2.0/30", "192.0.2.15/32"]
ip = ["192.0.2.0/28"]
ip_minutes = 60
snmp = ["192.0.2.8"]
snmp_minutes = 120
ssh = []
ssh_minutes = 0
ssh_driver = "ios"
known_hosts_file = "/etc/netbox-integrations/known_hosts"
credentials_file = "/etc/netbox-integrations/discovery.json"
```

Les fréquences admises, en minutes, sont `0, 1, 2, 3, 4, 5, 6, 10, 12, 15, 20, 30, 60, 120, 180, 240, 360, 480, 720, 1440`. Pour un agent donné, garder toutes les politiques actives ponctuelles ou toutes périodiques afin d’éviter la répétition involontaire d’une opération ponctuelle. Le calendrier cron utilise l’horloge d’Orb. Procéder à `discovery-stop` avant une modification, puis `configure` et explicitement `discovery-start`. Contrôler `discovery-report`. L’installation et le redémarrage de la VM ne lancent aucune découverte. Après un redémarrage, l’agent doit être réarmé. Diode n’applique pas les écarts. La relation IP–VM relève de l’import PVE.

### 9.4. Configurer la maintenance et lire la supervision

Les options suivantes se placent dans `[timers]`. Après modification, lancer `extensions configure` puis contrôler `systemctl list-timers --all 'netbox-*'`. Tester toute expression de calendrier avec `systemd-analyze calendar`. Éviter les chevauchements. Toutes les commandes partagent le verrou natif.

| Paramètre | Défaut et effet |
| --- | --- |
| `health_minutes` | `60`, entier de 5 à 1 440. Intervalle des sondes locales et authentifiées. |
| `maintenance` | `"*-*-* 01:45:00 Europe/Paris"`, calendrier systemd de la maintenance et de la sauvegarde quotidienne. Une période supérieure à 36 h finit par bloquer les imports. |
| `update` | `"Sun *-*-* 03:15:00 Europe/Paris"`, calendrier systemd de veille et mise à jour coordonnée. |
| `renew_days` | `0` pour une alerte seule ou entier de 15 à 90 pour renouveler les feuilles internes générées qui expirent dans ce délai. L’autorité, les certificats fournis et le certificat Web natif restent sous contrôle administrateur. |

La commande `versions` interroge le registre chargé, les environnements Python et les versions APT disponibles en cache. `check-update` consulte les métadonnées officielles. `update` conserve le relevé et peut qualifier un correctif 4.7.x jusqu’à 4.7.99 si le tag est publié, stable et associé à un commit précis, avec une empreinte `requirements.txt` déjà couverte par un verrou. Le résultat est conservé dans `/etc/netbox-integrations/patches.json`. Le candidat doit encore passer les contrôles de dépendances, de chargement, de migration et de santé. Le marqueur de pause empêche la bascule. Les nouveaux couples de plugins, SDK, images et versions de moteur exigent la révision coordonnée des verrous et leur recette. Les paquets de sécurité Debian suivent la politique native de la section 3.

`metrics` fournit du JSON sans dépendance de supervision. Les heures sont des secondes Unix. Suivre `free_bytes`, `transaction`, `services`, `certificates`, `last_backup`, `last-action`, `versions` et `sync-status`. Les rubriques apparaissent à mesure des exécutions. `last_success` signale le dernier cycle entièrement réussi. `created` et `updated` comptent les opérations du plan appliqué, la création d’interface inclut sa MAC. Une valeur ancienne ou absente exige de vérifier le journal et l’état des minuteurs. Les contrôles planifiés ne remplacent pas une alerte externe si la VM elle-même s’arrête.

### 9.5. Protéger les contributions et les sauvegardes

Utiliser un clone complet avec toutes les branches distantes à jour et [Gitleaks 8.30.1](https://github.com/gitleaks/gitleaks/releases/tag/v8.30.1) vérifié. Depuis le clone de développement, ces commandes activent le contrôle local avant commit puis analysent les références et l’index.

```bash
git fetch --all --tags
git config core.hooksPath .githooks
bash extensions/tests/audit.sh
```

Contrôler aussi les exemples, adresses, noms et journaux par revue humaine. Le scanner ne reconnaît pas toutes les données d’exploitation. En cas de fuite, révoquer ou renouveler immédiatement l’élément concerné et analyser les accès. Toute réécriture de l’historique nécessite une décision explicite.

## Premier peuplement complet de NetBox

La 2.1 est **en recette**. Ce parcours part de la 2.0 avec Proxbox installé. Pour une VM vierge, effectuer les sections 1, 2 et 8 jusqu’à 8.6. Pour une version antérieure à la 2.0, lire aussi la [migration précédente](extensions/docs/migration-v2.md). Valider la procédure sur une copie isolée avant la production. Une installation, une migration du fichier ou un contrôle de santé ne lance aucun import.

### Convention pour les 17 étapes

Utiliser un shell Bash d’administration sur la VM, depuis le clone complet. Le chemin proposé ci-dessous est à adapter au clone existant. Les commandes du gestionnaire s’exécutent sous root, y compris les lectures de secrets. Conserver cette session pour les étapes suivantes. Si le dépôt appartient à un compte de déploiement, exécuter les commandes Git sous ce compte.

```bash
sudo -i
umask 077
cd /opt/src/netbox-debian
NB=/usr/local/sbin/netbox-deploy
E=/etc/netbox-integrations
D=/var/lib/netbox-integrations
inv() { "$NB" extensions inventory "$@"; }
```

`inv` est une fonction de cette session. Par exemple, `inv status` exécute `/usr/local/sbin/netbox-deploy extensions inventory status`. Les codes suivants valent pour chaque étape utilisant le gestionnaire.

| Code | Lecture et suite à donner |
|---|---|
| 0 | Commande terminée. Lire aussi les lignes ignorées et l’état des sources. Un plan vide peut indiquer une sélection vide. |
| 1 | Refus ou échec. Contrôler le message, la sauvegarde, le fichier concerné et `extensions diagnose`. Après une coupure, comparer les objets et le registre avant toute reprise. |
| 2 | Syntaxe de commande invalide. Consulter `inv --help` ou `inv preview --help`. |
| 3 | Pendant la configuration des extensions, approbation des destinations requise. Suivre la section 8.6 et relancer `extensions configure`. |
| 4 | Conflit, disparition suspectée ou application partielle. Consulter `inv conflicts`. Après une application, les opérations indépendantes peuvent avoir réussi. Ne pas rejouer le même jeton de plan. |

**Règle de validation pour chaque import manuel**. Lire `"$D/inventory-report.json"` après chaque `preview`. Comparer les ID, les catégories, `before`, `values`, les associations et les conflits avec les sources. Après accord, exécuter le bloc suivant en collant l’empreinte **Plan SHA-256** de cette prévisualisation. Répéter ce bloc uniquement aux étapes qui nécessitent une écriture. Un plan manuel dure au maximum 15 minutes depuis le début de la collecte. Toute nouvelle prévisualisation remplace la précédente. Le moteur relit les sources, vérifie les associations et recalcule le plan sous verrou SQL. Un écart provoque un refus.

```bash
read -r -p 'Plan SHA-256 relu et approuvé > ' PLAN
inv apply "$PLAN"
unset PLAN
```

`preview` ne modifie aucun objet métier. Il écrit des fichiers privés de revue et effectue les sondes d’accès habituelles. Il ne simule pas chaque validation Django, les signaux, les webhooks ni les politiques locales. Une erreur de validation pendant l’écriture manuelle annule la transaction. Un conflit déjà listé exclut la décision concernée. Préférer une revue ciblée sans conflit. Les rapports contiennent des informations d’infrastructure. Les garder hors Git et limiter leur accès.

### 1. Contrôler l’existant

```bash
git status --short --branch
git rev-parse HEAD
"$NB" status
"$NB" extensions status
"$NB" extensions health
"$NB" extensions versions
```

Relever les versions, les modules, le cluster et les tâches actives. Conserver les changements locaux avant tout changement de branche. Un code 1 ou un service déclaré actif sans sonde réussie justifie un diagnostic avant migration.

### 2. Sauvegarder et migrer de la V2

Prévoir une courte interruption pour la sauvegarde à froid. Arrêter Orb si Discovery est installé et en cours. Relever l’ID retourné par la sauvegarde et vérifier une restauration sur un clone. Le marqueur de pause des mises à jour doit être conservé pendant la recette.

```bash
touch /etc/netbox-deploy/pause-auto-update
"$NB" extensions sync-revoke
# Seulement si Discovery est installé et en cours
"$NB" extensions discovery-stop
"$NB" extensions backup
git fetch origin main
git switch main
git merge --ff-only origin/main
bash netbox-debian.sh extensions dry-run
bash netbox-debian.sh extensions configure
inv migrate
inv validate
```

Le `configure` exécuté **depuis le clone** distribue la nouvelle révision du gestionnaire. En cas de code 3, terminer l’approbation avant `migrate`. Un refus Git nécessite de résoudre la divergence du clone sans écraser ses modifications. `sync-revoke` suspend définitivement l’ancienne autorisation jusqu’à une nouvelle revue. La migration crée `/etc/netbox-integrations/inventory.toml` en mode 0600 si absent. Elle conserve `site.toml`, les jetons et tout fichier personnalisé. La sélection initiale est vide. En cas de clé déplacée, corriger la section TOML signalée. Une clé globale écrite après `[vrfs]` appartient à cette table.

### 3. Vérifier les accès et les permissions

```bash
"$NB" extensions check
"$NB" extensions health
"$NB" extensions metrics
```

Attendre le succès des contrôles NetBox, Proxbox et PVE, du quorum et des destinations approuvées. Le rôle existant `Sys.Audit` et `VM.Audit` couvre le socle et les interfaces LXC. `VM.GuestAgent.Audit` permet la lecture réseau QEMU. `SDN.Audit` est requis seulement avec `sdn = true`. Aucun nouveau privilège par défaut. Voir les [permissions et flux](extensions/docs/exploitation.md). Pour une erreur TLS 92, suivre la section 9.1. Pour un 403, contrôler d’abord l’hôte HTTP, le filtrage, la cible approuvée et les droits des deux identités PVE. Ne jamais ignorer TLS.

### 4. Définir les sources et la sélection

```bash
editor "$E/site.toml"
editor "$E/inventory.toml"
chmod 600 "$E/site.toml" "$E/inventory.toml"
inv validate
```

Modifier les sections existantes une seule fois. L’exemple ci-dessous couvre trois nœuds, deux invités nouveaux et une VM déjà connue. Les ID sont fictifs. Laisser `nodes` vide jusqu’à confirmation des équipements de l’étape 8. `enabled = false` sous `[sync]` conserve la sélection manuelle. Activer le minuteur à l’étape 15.

```toml
# site.toml, racine avant toute section
cluster_name = "lab"
expected_nodes = 3
netbox_cluster_id = 11
sdn = false

[sync]
enabled = false
mode = "manual"
exclude_ids = [900]
exclude_ranges = ["950-959"]
exclude_tags = ["hors-inventaire"]

[guests]
"821" = 0
"822" = 0
"823" = 71

[nodes]
# "node-a" = 41
# "node-b" = 42
# "node-c" = 43
```

Dans `inventory.toml`, remplacer la ligne `enabled` à la racine. N’activer que les catégories retenues. `enabled` permet la prévisualisation et la demande d’approbation. Il ne suffit pas à autoriser une écriture.

```toml
enabled = ["vm","ip","disks","vrfs","vlans","prefixes","devices","topology"]
exclude_interfaces = ["docker*", "821/net9"]
exclude_networks = ["198.51.100.128/25"]
```

Utiliser le [modèle minimal](extensions/config/inventory.example.toml) ou le [scénario complet de laboratoire](extensions/config/inventory.lab.toml) avec [CSV](extensions/config/prefixes.example.csv) et relevés [A](extensions/config/switch-a.example.json) et [B](extensions/config/switch-b.example.json). Le scénario complet inclut les catégories sensibles pour démonstration. Ne jamais le déployer tel quel sur un système réel. Les chemins déclarés doivent exister. `validate` contrôle la syntaxe, les types, les relations déclaratives et les sources locales. Les références NetBox et les droits distants se vérifient ensuite par prévisualisation.

### 5. Définir et importer les VRF

Ajouter à la fin de `inventory.toml` les tables nécessaires. Un `id` lie une VRF existante après vérification de son nom, un RD identifie une VRF à créer ou à retrouver. Réserver `global` à la table globale. Voici deux exemples indépendants.

```toml
[[routing]]
key = "blue"
name = "Exemple bleu"
rd = "64512:101"

[[routing]]
key = "red"
name = "Exemple rouge"
id = 12

[[context]]
bridge = "br-a"
site = 1
group = 1
vrf = "blue"

[[context]]
bridge = "br-b"
site = 2
group = 2
vrf = "red"
```

```bash
inv validate
inv preview --only vrfs
less "$D/inventory-report.json"
```

Appliquer le plan relu avec le bloc de validation. Un nom homonyme avec un RD différent exige une décision sur l’association. Les anciennes règles `[vrfs]` de `site.toml` restent utilisables. Le préfixe le plus spécifique s’applique en l’absence de contexte explicite et non ambigu. Un réseau inconnu est signalé, sans affectation globale implicite.

### 6. Importer les VLAN

Les sites et groupes doivent exister dans NetBox. Pour une VM sans site, choisir un groupe dont la portée est le site voulu. Le VLAN est alors porté par ce groupe sans site direct incompatible. Associer les noms confirmés aux VID détectés sans nom.

```toml
[[vlan]]
vid = 17
name = "Bleu"
site = 1
group = 1

[[vlan]]
vid = 17
name = "Rouge"
site = 2
group = 2
```

```bash
inv preview --only vlans
```

Vérifier puis appliquer le plan. Les deux VID 17 sont distincts. Un VNI VXLAN ne crée aucun VLAN. Le moteur conserve un VID sans nom en observation. En cas de conflit, vérifier groupe, site, nom et source. Les associations aux ports encore absents seront revues après leur création.

### 7. Importer les sous-réseaux

Choisir TOML, CSV ou les deux sans doubler une même déclaration. Exemple TOML à ajouter à la fin du fichier.

```toml
[[subnet]]
prefix = "192.0.2.0/24"
vrf = "blue"
status = "container"

[[subnet]]
prefix = "192.0.2.0/25"
vrf = "blue"
site = 1
group = 1
vid = 17
gateway = "192.0.2.1"
```

Pour le CSV, préparer une copie UTF-8 du modèle hors du dépôt, garder l’en-tête et remplacer chaque valeur par des données validées. Définir `csv = "/etc/netbox-integrations/prefixes.csv"` à la racine. Ne pas activer les lignes fictives.

```bash
inv validate
inv preview --only prefixes --format json > /root/plan-prefixes.json
less /root/plan-prefixes.json
```

Le champ `digest` du JSON est l’empreinte du plan. Appliquer après contrôle du masque, des doublons, du rôle et des associations. NetBox calcule la hiérarchie dans chaque VRF. Les /31 et /127 sont admis. Une adresse isolée sans masque, une route par défaut et un masque hôte ne déclenchent aucune déduction de réseau. La passerelle est conservée comme observation. Corriger un parent réservé ou une divergence de portée avant toute application.

### 8. Associer les nœuds physiques

```bash
editor "$E/site.toml"
inv validate
inv preview --only vm
```

Renseigner `[nodes]` avec le nom exact de chaque nœud et l’ID de son équipement existant, comme à l’étape 4. Vérifier son rattachement au cluster. En l’absence de preuve, laisser l’entrée absente. Relire le champ `device_id` avant création. Cette étape ne crée aucun serveur par son nom.

### 9. Importer les VM et les conteneurs

```bash
inv preview --only vm
inv conflicts
```

Contrôler les VMID, identités de génération, MAC, CPU, mémoire, état et nœud. Appliquer le plan. La catégorie `vm` inclut les interfaces virtuelles et leur MAC. L’ID 0 autorise une création si aucune collision n’est détectée. Un équipement homonyme, une MAC ambiguë ou un VMID réutilisé demande une vérification. Pour une VM manuelle, renseigner l’ID exact dans `[guests]`. Ses champs manuels restent protégés.

### 10. Importer les disques

```bash
inv preview --only disks
less "$D/inventory-report.json"
```

Comparer `guests[].drives` avec la configuration courante. Sur une VM de test, `scsi0` sur `store-a` de 10 Gio et `sata2` sur `store-b` de 512 Mio doivent donner deux disques. Un conteneur peut avoir `rootfs` et `mp0` sur deux stockages. Les contrôleurs IDE, SATA, SCSI et VirtIO sont reconnus. Le nom NetBox est stable, la description indique le contrôleur et le volume. Le rapport détaille taille, cache, format, série, options et montage quand disponibles. Appliquer après avoir contrôlé les exclusions.

NetBox agrège les `VirtualDisk`. Chaque capacité est arrondie au Mo ou au Mio supérieur selon `DISK_BASE_UNIT`. Le rapport garde les octets et la base. `maxdisk` ne sert pas au calcul. L’occupation Ceph et l’usage dans le système de fichiers invité restent inconnus. Un total manuel ou un disque non géré bloque la prise en charge de cette VM. Vérifier toute disparition. Pour un déplacement sans série stable, déclarer uniquement après confirmation `[[storage]]` comme dans le modèle complet. Aucun disque existant n’est supprimé ou réduit.

### 11. Associer interfaces et adresses IP

```bash
inv preview --only ip,vrfs,vlans
```

Appliquer après vérification de la MAC et du contexte de chaque adresse. Ce lot autorise aussi les créations de VLAN et de VRF affichées. Utiliser `--only ip` pour limiter les écritures aux adresses. Deux interfaces sur `br-a` et `br-b` peuvent porter la même IPv4 dans deux VRF. Plusieurs IP sur `net0` restent distinctes. Une IP déjà affectée ailleurs ou sans propriétaire vérifiable reste en conflit. Une VM arrêtée garde son historique. Vérifier `warnings`, `evidence` et `missing` avant de conclure à un changement DHCP.

Pour renseigner une principale absente, ajouter `primary` dans `enabled` puis les règles ci-dessous. La première règle qui donne une priorité unique par famille gagne. En cas d’égalité au meilleur rang, corriger les règles. Une principale renseignée reste intacte.

```toml
[[priority]]
prefix = "192.0.2.90/32"
interface = "net0"
vid = 17
vrf = "blue"

[[priority]]
interface = "eth0"
vrf = "red"
```

```bash
inv preview --only primary
```

### 12. Découvrir les équipements

Utiliser uniquement les cibles autorisées de la section 8.8. Pour Orb, installer les secrets et les clés d’hôte vérifiées, définir les politiques, puis exécuter les commandes suivantes si Discovery est installé. Une modification des paramètres Orb demande un `configure`, agent arrêté.

```bash
"$NB" extensions discovery-start
"$NB" extensions discovery-report
# Après la collecte ponctuelle
"$NB" extensions discovery-stop
```

Pour exploiter des entités Diode récentes, poser `diode = true` à la racine et déclarer la source exacte relevée dans `discovery-report`. Exemple à adapter.

```toml
[[device]]
key = "a"
name = "switch-a"
serial = "fixture-a"
site = 1
source = "diode"
feed = "source-de-laboratoire"
model = 1
role = 1
ports = { eth1 = "1000base-t" }
```

Autre entrée prise en charge, les relevés locaux des deux équipements du modèle complet, déposés en mode 0600 par un collecteur autorisé. Le [contrat des sources](extensions/docs/inventaire-21.md) décrit leur normalisation. Un relevé sans série concordante, périmé ou inaccessible produit un diagnostic. L’observation ICMP seule ne permet aucune attribution de port.

```bash
inv validate
inv preview --only devices
```

Appliquer après contrôle des modèles et rôles. Pour les interfaces créées par un modèle d’équipement, confirmer leurs ID dans `bindings` si la MAC ne suffit pas. Refaire une prévisualisation `--only devices,vlans` pour les associations.

### 13. Prévisualiser la topologie

```bash
inv preview --only topology --format csv > /root/topologie.csv
inv conflicts
less "$D/inventory-report.json"
```

Les états sont `confirmé`, `probable`, `incertain` et `conflictuel`. La topologie seule n’écrit aucun câble. Vérifier les identités, le sens des relevés, les membres de LAG et les connexions existantes. Un bridge ou une MAC ne constitue pas une preuve de câblage.

### 14. Valider les changements

Pour créer des câbles, ajouter explicitement `cables` à la liste `enabled`, puis examiner un lot dédié. Les deux ports physiques doivent déjà exister. La relation LLDP ou CDP doit être réciproque, sans ambiguïté ni occupation incompatible. Un lien remonté uniquement par Diode reste une piste. Aucun type de média n’est déduit.

```bash
inv preview --only topology,cables
```

Utiliser le bloc de validation en tête de chapitre. Retirer ensuite `cables` de `enabled` si son usage est ponctuel. Pour une revue globale, lancer `inv preview` sans `--only`. Le même bloc `inv apply` permet alors une application globale après examen de toutes les propositions.

### 15. Activer les synchronisations automatiques

Dans `site.toml`, définir `[sync]` avec `enabled = true` et `mode = "all"` pour inclure les futurs invités du cluster, ou `"list"` avec `ids`, ou `"ranges"` avec `ranges`. Conserver les exclusions. Valider à nouveau le fichier puis examiner les changements. La commande `authorize` remplace la politique 2.1 précédente pour le périmètre exact de la revue. Utiliser **Politique SHA-256**, distincte de l’empreinte ponctuelle.

```bash
editor "$E/site.toml"
inv validate
inv preview --only vm,ip,disks,vrfs,vlans,prefixes,devices,topology
# Après revue du plan et du périmètre
read -r -p 'Politique SHA-256 approuvée > ' POLITIQUE
inv authorize "$POLITIQUE"
unset POLITIQUE
systemctl list-timers netbox-integrations-sync.timer
inv status
```

Cette sélection exclut les câbles et les principales. Pour une politique complète incluant ces deux catégories, les activer explicitement et refaire la revue avec `inv preview` sans filtre. Ne jamais approuver une empreinte extraite automatiquement. Le minuteur mutualise les collectes dues. Le fichier privé `sync.approved` lie la politique au cluster, aux destinations, aux associations, aux options et aux déclarations, CSV compris. Un changement impose une nouvelle revue. Les relevés d’équipements peuvent évoluer dans le périmètre autorisé. Aucune reconstruction de NetBox pour ces réglages. Une sauvegarde vérifiée de moins de 36 heures est obligatoire à l’autorisation et à l’écriture.

### 16. Vérifier le rejeu

```bash
inv status
inv preview --only vm,ip,disks,vrfs,vlans,prefixes,devices,topology
inv conflicts
"$NB" extensions metrics
journalctl -u netbox-integrations-sync.service --since today --no-pager
```

À sources identiques, attendre `created = 0`, `updated = 0` et `deleted = 0`. Vérifier les conflits et les éléments ignorés même si les compteurs d’écriture sont nuls. Une nouvelle interface créée par le modèle d’un équipement ou une IP DHCP modifiée peut nécessiter un autre cycle. Une synchronisation automatique invalide le plan manuel en attente.

### 17. Vérifier le résultat dans NetBox

```bash
"$NB" extensions health
inv status
"$NB" extensions versions
```

Contrôler quelques VM dans Virtualization, leurs disques, interfaces, adresses et principales. Dans IPAM, rechercher un même VID et un préfixe dans chacun des deux contextes. Dans DCIM, vérifier le parent de LAG et les extrémités d’un câble. Dans Topology Views, sélectionner le groupe habituel et les câbles physiques. Comparer les positions et champs personnalisés aux témoins d’avant import. Ces vérifications visuelles complètent les sondes et n’effectuent aucune configuration.

### Référence de la configuration 2.1

| Clé ou table | Valeur initiale et domaine |
|---|---|
| `enabled` | Liste vide. Catégories uniques `vm`, `ip`, `primary`, `disks`, `vrfs`, `vlans`, `prefixes`, `devices`, `topology`, `cables`. |
| `workers`, `timeout`, `attempts` | 2 travailleurs de collecte invités (1 à 8), 20 secondes par requête directe PVE (3 à 60), 2 tentatives (1 à 3). Pas de répétition automatique des refus d’authentification. |
| `disk_classes` | `["data","rootfs","mount"]`. Ajouter `efi` ou `tpm` si souhaité. Les autres catégories techniques, bind mounts et tailles absentes restent descriptifs. |
| `exclude_interfaces`, `exclude_networks` | Listes vides. Motifs sensibles à la casse sur interface, nom invité ou `VMID/interface` et CIDR IPv4 ou IPv6. Filtrent l’exploitation des adresses, sans effacer les interfaces. |
| `diode`, `max_age` | `false` et 480 minutes (1 à 1 440). Le délai borne les relevés JSON et les observations Diode utilisés. |
| `csv` | Chaîne vide, ou chemin absolu vers un CSV privé au format fourni. Champs vides facultatifs, entiers décimaux. |
| `[minutes]` | De 1 à 10 080 minutes par clé. `vm`, `ip` et `primary` à 5. `disks` à 15. `vrfs`, `vlans`, `prefixes` et `conflicts` à 60. `devices`, `topology` et `cables` à 360. Les intervalles sont des minima, la durée de collecte et le verrou retardent éventuellement le prochain passage. |
| `[[routing]]` | `key`, `name`, puis `id` existant ou `rd` vérifié. `description` facultative à la création. |
| `[[context]]` | Exactement un `bridge` ou une clé `device`. `interface` et `vid` facultatifs pour préciser la sélection. Indiquer `vrf`, `site` ou `group`. La règle la plus précise doit être unique. Répéter tous ses champs, sans héritage implicite. |
| `[[vlan]]` | `vid` de 1 à 4094, `name` et `site` ou `group`. `description` facultative et `status` parmi `active` par défaut, `reserved` et `deprecated`. |
| `[[subnet]]` | `prefix` CIDR canonique et `vrf` explicite. `site`, `group`, `vid`, `role`, `gateway`, `description` et `status` facultatifs. Mêmes statuts que VLAN avec `container` en plus. |
| `[[priority]]` | Au moins un critère parmi `prefix`, `vrf`, `vid` et `interface` (motif). Les critères d’une règle sont cumulatifs. Aucune règle initiale. |
| `[[storage]]` | `vmid` entier, `volume` actuel et `alias` égal à l’ancien identifiant complet. Utiliser après vérification du déplacement. |
| `[[device]]` | `key` unique, `name` exact, `serial`, `site`, `id` existant ou `model` et `role`. `source` vaut `napalm` par défaut, `snmpv3`, `ssh`, `manual` avec `file`, ou `diode` avec `feed`. `ports` associe les noms aux types NetBox, `bindings` aux ID existants. |
| `[[observation]]` | `file` absolu et `source` parmi `arp`, `dhcp`, `discovery`. Voir le contrat JSON. |

Toutes les tables répétées sont vides par défaut. Les ID de site, groupe, modèle, rôle, interface et objet sont des entiers NetBox strictement positifs. Les valeurs 0 permises par la V2 sont documentées en section 8.4. Les secrets ne figurent jamais dans ces tables.

### Exploitation et arrêt

```bash
inv pause
inv status
# Après analyse et contrôle des accès
inv resume
# Pour supprimer l’autorisation et désactiver le minuteur
inv revoke
```

La pause bloque aussi l’application manuelle. Elle conserve la possibilité de prévisualiser. `resume` réarme une politique existante, `revoke` exige une nouvelle approbation. Le minuteur V2 reste unique. Les commandes historiques restent disponibles pour leur périmètre d’origine. Révoquer la politique active avant de changer de mode d’écriture. Les [contrats, limites et diagnostics](extensions/docs/inventaire-21.md), la [restauration et désinstallation](extensions/docs/exploitation.md#restaurer-et-désinstaller) et le [rapport 2.1](extensions/docs/validation-21.md) complètent ce parcours.

## Références

- [Installation NetBox](https://netbox.readthedocs.io/en/stable/installation/)
- [Montée de version NetBox](https://netbox.readthedocs.io/en/stable/installation/upgrading/)
- [Versions officielles NetBox](https://github.com/netbox-community/netbox/releases)
- [ANSSI · Recommandations de configuration d’un système GNU/Linux](https://messervices.cyber.gouv.fr/documents-guides/fr_np_linux_configuration-v2.0.pdf)
