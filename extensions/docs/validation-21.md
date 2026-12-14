# Rapport technique 2.1 du 14 décembre 2026

**Recette partielle. Aucune version stable.** Départ sur `7240e9b`, conservé dans `restore/pre-v2.1-main-7240e9b`. Aucun accès à la VM de production, aux équipements ni aux identifiants de l’exploitant. Les sources d’inventaire utilisées pour les essais sont fictives.

## Contrôles exécutés

| Nature | Résultat et portée |
|---|---|
| Régression automatisée | 56 tests réussis sans saut sous Python 3.13, dont les 39 tests V2 et 17 nouveaux tests. Rendu Compose avec les modèles Diode épinglés et essais Nginx en boucle locale. Ces tests incluent des doubles de services, des fichiers temporaires et des contrôles de fonctions. |
| Statique | Analyse des scripts Bash par ShellCheck au niveau warning. Ruff sur les imports et noms Python. Vérification des unités d’extensions sur copies locales avec substitution des exécutables non installés et unité Docker factice. Ces contrôles ne démarrent pas systemd. |
| Configuration simulée | Migration sans écrasement, deuxième passage, erreur de section, clé inconnue, types, CIDR, chemin, modèles TOML, JSON et CSV. Simulation des permissions des fichiers dans les tests non privilégiés. Contrôle du périmètre, refus d’une politique modifiée, pause, retrait, calendrier, attente progressive et contrôle de sauvegarde. |
| Protocoles simulés | Serveur HTTPS de laboratoire et SDK pour l’erreur TLS 92, refus d’une CA, d’un nom ou d’un port distinct. Serveur gRPC local avec TLS, pagination, authentification et projection d’un port et d’un VLAN. Le serveur gRPC et le client utilisent le schéma de test de la projection. Ce contrôle ne qualifie pas un serveur Diode réel. |
| Migration NetBox réelle | Reprise d’une base de laboratoire, tests V2 incluant les destinations du plugin et les imports, puis migrations 4.7.6 vers 4.7.7. Les empreintes ciblées avant et après migration étaient identiques. `manage.py check` sans anomalie finale. L’avertissement Proxbox W107 est apparu pendant la migration. Les détails et limites figurent dans le [rapport V2](validation.md). |
| Écritures NetBox réelles | Python 3.13.5, NetBox 4.7.7, PostgreSQL 17 et Redis locaux. QEMU et LXC simulés. Création de deux VM, quatre disques, interfaces, adresses, principale, deux VLAN 17 dans des groupes de sites distincts, VRF et préfixes superposés. Liaison de la VRF à la vNIC gérée. Deuxième cycle sans création ni modification métier, sans disparition signalée. |
| Évolution et refus | Extension du disque de 10 à 20 Gio, déplacement avec série, passage de SCSI à VirtIO et migration simulée du nœud. ID du disque conservé, rejeu vide. Disparitions IP et disque sans suppression, modification manuelle de description protégée, conflit IP, état signé VM, contrôle d’un champ personnalisé, refus d’un périmètre modifié. |
| Réseau et topologie | Création DCIM sur relevés fictifs, ports physiques et virtuels, rattachement d’un membre de LAG. Un câble confirmé créé puis rejeu vide. Refus de remplacer le câble ou de câbler un agrégat. La fonction de construction du graphe du plugin Topology Views 5.0.3 a renvoyé deux nœuds et une arête, avec coordonnées existantes conservées. Aucune validation visuelle dans un navigateur. |
| Chaîne du gestionnaire | `recette_v21.py` traverse la sélection, la collecte LXC, la politique, le registre, le plan, son application, l’autorisation puis le cycle périodique inchangé et le respect de l’échéance. Vraies écritures ORM, transport PVE, contrôle de santé, changement d’identité système, disponibilité de la sauvegarde et gestionnaire de services simulés. |
| Reprise et restauration | Exception injectée à l’écriture d’un disque. Transaction annulée, empreintes inchangées puis application du plan réussie. Séparément, sauvegarde PostgreSQL au format personnalisé, modification volontaire de deux lignes de disques, restauration dans une autre base puis permutation transactionnelle. Après retour, comparaison identique des 86 lignes contrôlées dans 44 tables. Ce décompte concerne le jeu de restauration, avant l’ajout du scénario LXC supplémentaire. |
| Mises à jour | Tests V2 de refus d’un verrou ou d’une empreinte de dépendances non conforme, calcul de changement par composant, migration de laboratoire. Aucune mise à jour automatique du système de production. |

## Reproduire les essais

Depuis la racine d’un clone propre, avec Python 3.13 et les dépendances de test de la V2, appliquer les [instructions du laboratoire V2](validation.md). `NGINX_LIVE=1` requiert les chemins de Nginx, de Compose et des sources Diode indiqués dans ce guide. Un environnement incomplet peut provoquer des sauts. Contrôler la ligne finale du rapport.

```bash
python3 -B -m unittest discover -s extensions/tests -v
bash -n netbox-debian.sh
bash -n extensions/bin/netbox-integrations
bash -n extensions/bin/prepare-proxmox
shellcheck -S warning netbox-debian.sh extensions/bin/* extensions/tests/audit.sh extensions/templates/*.sh
bash extensions/tests/audit.sh
```

Le scénario intégré crée des données et exige une base **jetable** issue de la fixture V2, après `recette_sync.py` et migration 4.7.7. Préparer un nouveau clone de cette base pour chaque exécution. Le fichier de configuration Django du laboratoire doit sélectionner réellement cette base PostgreSQL en boucle locale et utiliser son propre Redis. Le nom de la base doit commencer par `lab21`. Le script contrôle le nom et l’hôte effectifs. Utiliser le Python de cet environnement NetBox avec ses plugins. Les chemins ci-dessous sont fictifs.

```bash
export LAB_DISPOSABLE=1
export LAB_DB=lab21recette
export NB_RELEASE=/srv/lab/netbox-4.7.7
/srv/lab/venv/bin/python -B extensions/tests/recette_v21.py
```

La variable `LAB_DB` est une convention de la configuration de test. NetBox ne la lit pas nativement. Ne jamais diriger ces tests vers une instance de production.

## Ce qui reste à qualifier

- Démarrage complet sur Debian 13 vierge et migration depuis une VM V2 réelle avec ses unités, ses secrets et son historique. Les tests de migration SQL et de fichiers ne couvrent pas ce parcours complet.
- Cluster PVE 9 à trois nœuds avec quorum, migration HA, Ceph, SDN, réponses des versions réellement installées, invités arrêtés, délais et volumes mutualisés. Le rôle n’a pas été créé ni testé sur un hôte réel.
- Échanges réels entre Orb, Hydra, Diode, le plugin, les cibles SNMPv3 et les pilotes SSH. Contrôler la présence des numéros de série, les noms de ports et la fraîcheur des relevés. Un collecteur externe de voisinage directionnel peut être nécessaire.
- Comportement des ACL locales, règles de validation personnalisées, traitements asynchrones et webhooks. Essais de charge et durée des verrous sur la volumétrie réelle.
- Déclenchements systemd, rotation, renouvellement, mise à niveau interrompue, récupération exhaustive des fichiers, certificats, bases, volumes Docker et autorisations. L’essai SQL isolé ne constitue pas un test de `extensions rollback` complet.

Respecter les [limitations par source](inventaire-21.md). Garder les tâches de production suspendues pendant la recette de site. Aucun résultat de laboratoire ne vaut autorisation d’écrire sur l’inventaire d’exploitation.
