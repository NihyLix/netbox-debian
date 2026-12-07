# NetBox sur Debian 13

Installation native pour une VM Proxmox dédiée. PostgreSQL, Redis, Gunicorn, le worker NetBox et Nginx sont gérés par systemd. Le script détecte la dernière version stable compatible de NetBox à l’installation et prend en charge les branches de la version majeure 4. La version stable vérifiée lors de la préparation du dépôt est **v4.7.6**.

## Préparer la VM

- Debian 13 minimal avec systemd, une IPv4 fixe, une résolution DNS fonctionnelle et un accès sortant aux dépôts Debian, à GitHub et à PyPI. Prévoir 2 vCPU, 4 à 8 Gio de RAM et 40 Gio de disque pour démarrer, puis ajuster selon l’inventaire et les sauvegardes.
- Sur Stormshield, autoriser TCP 8443 vers la VM depuis l’IPv4 source de Traefik. Réserver SSH au réseau d’administration. Le backend Web TCP 8001 reste en boucle locale. PostgreSQL utilise un socket Unix côté application et Redis reste en boucle locale avec la configuration Debian par défaut. Vérifier les écoutes avec `ss -lntp`.
- Créer le DNS de NetBox vers Traefik. Préparer un certificat backend dont le SAN contient ce FQDN, ainsi que sa chaîne et sa clé, depuis votre PKI. Sur la VM, placer la chaîne dans `/etc/netbox-tls/fullchain.pem` et la clé dans `/etc/netbox-tls/privkey.pem`. Réserver ce dossier à root et appliquer les droits 0600 à la clé.
- Récupérer le dépôt privé depuis un poste GitHub autorisé et transférer le script sur la VM. L’accès à ce dépôt privé est uniquement nécessaire pour récupérer le script. Les mises à jour NetBox utilisent le dépôt officiel public.

## Installer et vérifier

Remplacer les deux valeurs d’exemple, puis lancer sur la VM.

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

## Exploiter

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

Les sauvegardes sont stockées dans `/var/backups/netbox-managed`. Chaque jeu contient un export PostgreSQL, l’archive des fichiers et secrets NetBox, la version et les empreintes SHA-256. La sauvegarde quotidienne est à chaud. En cas d’écriture simultanée d’une pièce jointe, prendre la sauvegarde à froid de la mise à jour comme référence de cohérence. Redis contient les caches et files de tâches. Ces files ne sont pas incluses dans le dump logique. Le certificat backend et sa clé sont gérés à part. Restreindre l’accès aux archives, les répliquer hors VM et tester périodiquement une restauration. Sur Proxmox, programmer aussi le backup PBS de la VM et vérifier qu’il englobe les disques applicatifs.

### Reprise après une mise à jour interrompue

Le fichier `/var/lib/netbox-managed/upgrade.pending` indique l’ancienne version, la cible et le répertoire de sauvegarde. Nginx renvoie 503 pendant cette phase. Ne supprimer ce fichier qu’après une validation de la reprise. Un changement de version de code seul peut laisser le schéma PostgreSQL incompatible.

1. Arrêter les deux minuteurs applicatifs et les services `netbox-managed-web` et `netbox-managed-worker`. Vérifier les journaux.
2. En présence d’une sauvegarde pré-migration, lancer `sha256sum -c SHA256SUMS` depuis son répertoire. Restaurer le dump sur une VM de recette, ou dans une nouvelle base sur la VM, en exécutant `pg_restore --exit-on-error`. Sur la VM, le rôle PostgreSQL `netbox` existe déjà. Créer la nouvelle base avec ce rôle comme propriétaire. Utiliser `sudo -u postgres pg_restore --exit-on-error -d netbox_recovery < netbox.dump` depuis le répertoire de sauvegarde, en tant que root. Restreindre son accès avec `REVOKE CONNECT ON DATABASE netbox_recovery FROM PUBLIC;`.
3. Sur la VM d’origine, après validation du dump, renommer la base en échec pour la conserver et renommer la base restaurée en `netbox`. Exécuter les deux renommages depuis la base `postgres`, après avoir confirmé l’absence de connexions à ces bases. Restaurer les fichiers et secrets issus du même jeu si nécessaire, après contrôle de la liste de l’archive et préservation de l’état actuel.
4. Pointer `/opt/netbox-managed/current` vers `/opt/netbox-managed/releases/vX.Y.Z` en remplaçant le tag par la version sauvegardée. Créer temporairement `/run/netbox-deploy-allow-start` pour démarrer les deux services pendant que Nginx reste fermé. Tester PostgreSQL et le worker, puis la page locale avec `curl -fsS -H 'Host: netbox.example.internal' -H 'X-Forwarded-Proto: https' http://127.0.0.1:8001/login/ -o /dev/null`.
5. Après validation, retirer le fichier temporaire de démarrage et le marqueur de maintenance. Lancer `sudo netbox-deploy health` et tester depuis Traefik. Conserver la version en échec pour diagnostiquer. Déplacer son répertoire hors de `releases` avant de retenter le même tag.
6. Si la première installation a échoué avant toute mise en service, diagnostiquer la cause, déplacer la cible incomplète hors de `releases`, retirer le marqueur et relancer l’installation dans la même VM. Si l’état initial est incertain, repartir de la VM dédiée vierge.

## Durcissement et points de validation

Le script applique des mesures inspirées des recommandations ANSSI pour GNU/Linux. Il utilise un compte de service sans shell, des unités systemd confinées, des secrets générés localement, un filtrage du backend par IPv4 source, la validation TLS de bout en bout avec Traefik correctement configuré, des journaux persistants et des mises à jour de sécurité. Les journaux d’accès Nginx omettent les paramètres de requête et les en-têtes. Ils restent soumis à la rotation Debian. La durée d’historique des journaux système dépend du volume, avec un plafond de 1 Gio. Une conformité à un référentiel ANSSI se démontre sur le SI déployé.

Pour l’exploitation, configurer dans Zabbix la disponibilité HTTPS via Traefik, l’échec des unités de maintenance, l’âge de la dernière archive correcte, l’espace libre et l’expiration des certificats frontal et backend. Centraliser les journaux d’administration selon la politique SSI. Avec Keycloak, privilégier les comptes nominatifs, le MFA et des rôles NetBox limités. Conserver un compte d’administration de secours sous procédure.

## Références

- [Installation NetBox](https://netbox.readthedocs.io/en/stable/installation/)
- [Montée de version NetBox](https://netbox.readthedocs.io/en/stable/installation/upgrading/)
- [Versions officielles NetBox](https://github.com/netbox-community/netbox/releases)
- [ANSSI · Recommandations de configuration d’un système GNU/Linux](https://messervices.cyber.gouv.fr/documents-guides/fr_np_linux_configuration-v2.0.pdf)
