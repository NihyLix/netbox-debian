# Rapport de validation technique

**14 décembre 2026 — recette partielle. Aucune mise en production autorisée par ce rapport.**

## Bilan de la candidate 2.0

Les essais portent sur le code consolidé avec [la branche des extensions](https://github.com/NihyLix/netbox-debian/tree/dedfcf96e601e98a05046f0caa5e0611f2d3ecc8). Les observations du déploiement antérieur ont guidé les corrections. La VM de production et le cluster de l’exploitant n’ont fait l’objet d’aucune intervention.

| Nature | Résultat et limites |
| --- | --- |
| Régression automatisée | **39 tests réussis** avec les sources Diode épinglées, le rendu Compose et Nginx local. Les scénarios incluent la sélection de l’hôte, les exclusions, les calendriers, le rejet des politiques périmées, la détection d’une modification des fichiers de sauvegarde, le refus d’élargir une politique, les collisions, la disparition puis le retour d’un VMID et la qualification simulée d’un nouveau correctif. |
| Réel en laboratoire | Sur une copie PostgreSQL isolée, nouvelles écritures par l’ORM NetBox puis migration **4.7.6 → 4.7.7**. Comparaison exacte des empreintes de **41 lignes sur 38 tables** ciblées. Contrôle Django final sans anomalie. Un avertissement W107 reste possible à la migration, voir ci-dessous. |
| Entrées PVE simulées, ORM et base réels | Création QEMU et LXC, arrivée d’une nouvelle VM, rejeu vide, renommage, nœud modifié dans l’état suivi, CPU et statut mis à jour. Conservation de la mémoire corrigée manuellement, d’une description et d’un champ personnalisé. Nom en conflit et VMID réutilisé isolés. Le déplacement réel d’une VM PVE et le changement de matériel NetBox via `[nodes]` restent à tester. |
| TLS local et SDK réel | Chaîne de laboratoire volontairement sans usage de clé de CA. Erreur 92 reproduite en strict. Essai réussi en compatibilité sur la sonde, la requête GET et le contexte du SDK. Refus d’un mauvais nom, port et condensat de CA. La propriété root du PEM a été simulée. La CA réelle du site n’a pas été utilisée. |
| Binaire Hydra 26.2.0 réel | PostgreSQL local, deux réponses HTTPS 200 sur `/health/ready`, trois clients OAuth et double exécution du bootstrap. Adaptation des chemins et de la résolution vers le laboratoire. Réponses transitoires et erreurs permanentes testées séparément par doubles. Aucun conteneur lancé. |
| Proxbox API réel | Nouveau lanceur essayé avec TLS local et clé indépendante. Deux configurations, une destination NetBox, une PVE, aucune persistance du jeton temporaire. Sonde NetBox joignable. Les ressources et contrôles PVE étaient simulés. Aucune mesure du délai de démarrage sur le site. |
| Analyse statique et structurelle | Bash, ShellCheck au seuil warning, Ruff sur les imports et noms, `systemd-analyze verify` sur copies des unités et surcharges avec exécutables de substitution. Contrôle de la politique de reprise ciblée par doubles sans substitution PostgreSQL. |
| Confidentialité | Gitleaks 8.30.1 avec masquage intégral, analyse des 10 commits alors accessibles sur les branches et du contenu indexé. Aucun signalement. Revue des exemples et adresses, sans garantie d’exhaustivité. Aucun historique réécrit. |
| À valider | Debian 13 vierge avec systemd actif, adoption des correctifs en place, reconstruction complète du venv et des images, les trois combinaisons de modules, cluster réel, minuteurs sur plusieurs cycles, découverte autorisée de bout en bout, restauration coordonnée après panne et désinstallation. |

La simulation de l’API ne démontre ni l’exhaustivité des droits sur un cluster réel, ni l’efficacité de ses ACL. Les contrôles de version et l’égalité des dépendances ne garantissent pas la compatibilité fonctionnelle d’une publication future. Le suivi des VMID dépend des identifiants disponibles. Les observations réseau ne sont jamais une autorisation de modifier la topologie. La conservation des archives et quarantaines exige une surveillance de capacité. Une coupure entre deux systèmes ne constitue pas une transaction distribuée.

## Base de recette réutilisée

La référence analysée est le commit [f5e658a](https://github.com/NihyLix/netbox-debian/tree/f5e658a61d13249abbe627ef404a817e858ed2d2). Le README et le script complets ont été examinés. L’intégration reprend `site.env`, le lien `current`, les répertoires `releases`, la configuration et les exigences persistantes, les services natifs, le verrou commun, les marqueurs de maintenance et les horaires existants. L’activation est explicite.

## Environnement réel de la recette

Debian 13, Python 3.13.5, PostgreSQL 17.12 et Redis 8.0.2 locaux isolés. NetBox 4.7.6 avec Django 6.1.3 puis 4.7.7 avec Django 6.1.4. Le laboratoire utilise des ports locaux, un rôle de test et `psycopg-binary` 3.3.9. La cible utilise le socket Unix et `psycopg-c` 3.3.9 compilé. Pour chacun des deux environnements NetBox, 102 des 103 versions du verrou sont identiques, la liaison PostgreSQL est la différence. Les 85 versions verrouillées du backend concordent. Les services ont été lancés en processus de laboratoire. Le laboratoire ne fournit ni hôte systemd administrable, ni démon Docker utilisable, ni accès au cluster PVE de l’exploitant.

L’inventaire synthétique comprend site, équipement, deux interfaces reliées par un câble, cluster, VM existante, interface virtuelle, VRF, IP affectée, description manuelle et champ personnalisé. Aucun accès à l’inventaire de production. Aucune découverte de réseau client.

## Résultats antérieurs conservés pour comparaison

| Essai exécuté | Résultat et portée |
| --- | --- |
| Syntaxe et analyse | `bash -n`, ShellCheck au seuil warning, vérification Python des imports et des noms avec Ruff. Aide accessible depuis la sous-commande Bash. |
| Suite locale | 20 tests de la suite initiale, y compris refus d’un fichier Topology Views manquant, contrôle simulé des droits et de la valeur de la clé indépendante du backend, fusion et retrait des blocs, refus de dérive, réexécution sans redémarrage par doubles de test, matrice, contrôle de périmètre, refus d’approbation implicite, simulation de reprise et intégrité des fichiers. |
| Préparateur PVE | Interpréteur Bash et jq réels avec `pveum` et `pveversion` simulés. Le banc adapte UID, chemin du verrou et journal. Vérification du refus de divergence, des deux ACL, du mode sans agent et de la non-régénération du secret. |
| Installation des plugins | Migrations sur NetBox 4.7.6 déjà peuplé avec Topology Views 5.0.3. Chargement effectif de Proxbox 0.0.34 et de Diode 1.19.2. Les contrôles du plugin avant migration peuvent journaliser des tables encore absentes. Le contrôle final fait foi. |
| Mise à jour | Sur la base restaurée, six migrations 4.7.7 appliquées, contrôle des migrations restantes et des trois versions de plugins. Une cible 4.8.0 simulée a été refusée avant le gel. Le minuteur complet n’a pas été exécuté. |
| Conservation | Comparaison par clé primaire et empreinte de ligne sur 38 tables ciblées. Les 18 lignes contrôlées avant ajout ont subsisté. Le passage en 4.7.7 a conservé les 28 lignes de la première copie enrichie et les 32 lignes de la dernière copie avec QEMU et LXC. Le résultat ne généralise pas aux plugins tiers ou à des données absentes du jeu. |
| Fichiers statiques et worker | Collecte sur les deux versions et vérification de la lecture des fichiers CSS, JavaScript et de l’icône de routeur de Topology Views avec le compte du laboratoire. Le contrôle sous le compte Nginx réel reste à effectuer sur la VM. Avertissement W004 initial dû à la documentation non compilée. Construction Zensical sur 4.7.7, nouvelle collecte de 321 fichiers en plus des 415 déjà présents, puis `manage.py check` sans anomalie. Un worker RQ réel a exécuté des tâches sur Redis. La sonde de heartbeat a renvoyé vrai. |
| Avertissement Proxbox | Lors d’un autre passage de migration en 4.7.7 avec le jeton restreint, `netbox_proxbox.W107` a signalé que ce jeton ne peut pas lire la clé du plugin. L’avertissement reste visible. Le backend a reçu un fichier de clé indépendant pendant les essais HTTPS. Le [contrôle amont](https://github.com/emersonfelipesp/netbox-proxbox/blob/a93e7fbbca6f7ba99e193660931ac3f544f84f43/netbox_proxbox/security_checks.py) recommande cette séparation. Le contrôle final Django n’a signalé aucune anomalie, les empreintes avant et après migration concordent. |
| Autorisations | Jeton v2 du compte créé puis relu. Deuxième application des réglages sans modification. Avec le client REST Django, les deux destinations ont accepté une création HTTP 201 et une revue 200. Une mauvaise empreinte a produit 409, puis la bonne 200. |
| HTTPS Proxbox | Serveurs Gunicorn et Uvicorn réels, TLS de laboratoire. Un premier essai mono-processus a rencontré un délai lors du rappel. Avec trois processus et deux threads, deux configurations consécutives ont donné une seule destination NetBox, une seule destination PVE, aucun jeton temporaire restant et une sonde NetBox `reachable`. La désactivation de l’initialisation automatique des objets a été confirmée par `/extras/bootstrap-status`. L’API PVE était simulée pour le contrôle global. |
| Import | À partir d’entrées QEMU et LXC simulées, écritures réelles dans NetBox isolé. Vérification des relations VM, interfaces, MAC, IP et VRF. Deuxième plan sans création. Un mauvais rattachement à une VM de nom différent puis un conflit d’IP existante ont été refusés. Une exception injectée à l’écriture de l’IP a annulé les créations précédentes de la transaction. |
| Restauration | Export `pg_dump`, altération volontaire d’une description sur une copie, restauration isolée avec `pg_restore` et permutation transactionnelle des noms. La valeur initiale, le champ personnalisé, le câble et les IP ont été retrouvés. Cela ne valide pas encore la restauration groupée des fichiers, des unités et des volumes Docker. |
| Nginx et certificats | Génération d’une CA et de feuilles de test avec OpenSSL, vérification du SAN de la passerelle, deuxième rendu sans réécriture du Compose. Nginx 1.26.3 testé en utilisateur ordinaire avec adresse du pont remplacée par la boucle locale et répertoires temporaires. Requêtes HTTPS réelles vers un serveur local de test. Vérification du Host transmis, de l’autorisation, du rejet du mauvais Host, de la source non admise et du refus des routes d’application. |
| Compose et Orb | Trois sources amont vérifiées par empreinte. `docker-compose config` 2.26.1 avec le profil de découverte, neuf services sélectionnés sans ce profil, Orb absent par défaut, image par digest et stratégie de redémarrage vérifiées. Aucune image démarrée. |
| gRPC | Serveur TLS de test en boucle locale et réponses simulées conformes aux champs lus dans le [contrat Diode](https://github.com/netboxlabs/diode/blob/0318ec1e49d4fbf1c9c6dab13f9e934ac920dc69/diode-proto/diode/v1/reconciler.proto). Vérification du chemin, des métadonnées Bearer et de deux pages. Aucune preuve d’intégration avec le serveur Diode réel. |
| systemd | `systemd-analyze verify` sur copies des unités, exécutables absents remplacés par `/usr/bin/true` et service Docker simulé. Contrôle structurel uniquement. |
| Veille | Lecture effective des métadonnées PyPI et tags GitHub avec version locale injectée. Des publications plus récentes du plugin et du backend ont été signalées. Les verrous sont restés inchangés. |

## Reproduire les essais locaux

Depuis la racine du dépôt, sur un poste de test Debian 13 équipé de Python 3.13, jq, OpenSSL et ShellCheck, lancer les vérifications suivantes. Elles ne requièrent pas root.

```bash
for f in netbox-debian.sh extensions/bin/* extensions/templates/*.sh
do
    bash -n "$f" || exit 1
done
shellcheck -S warning netbox-debian.sh extensions/bin/* extensions/templates/*.sh
python3 -B -m unittest discover -s extensions/tests -v
```

Le test des modèles est ignoré sans `DIODE_DOCKER`. Pour la suite complète, fournir PyYAML, le répertoire `diode-server/docker` extrait du commit indiqué dans [diode.json](../locks/diode.json), le chemin absolu du binaire Compose v2 autonome ou du plugin CLI et celui de Nginx. `NGINX_LIVE=1` réserve temporairement les ports locaux 19443 et 19444. N’utiliser que sur un poste de test libre. Les tests simulent les droits de groupe des fichiers.

```bash
export DIODE_DOCKER=/opt/recette/diode/diode-server/docker
export COMPOSE_BIN=/usr/libexec/docker/cli-plugins/docker-compose
export NGINX_BIN=/usr/sbin/nginx
export NGINX_LIVE=1
python3 -B -m unittest discover -s extensions/tests -v
```

Sur un poste de test isolé disposant du venv backend verrouillé et du port de boucle locale 8006 libre, exécuter `/chemin/venv-api/bin/python -B extensions/tests/recette_tls.py`. Cette recette génère ses propres certificats temporaires.

Dans un environnement avec les dépendances du plugin Diode, `python -B extensions/tests/recette_grpc.py` exécute la sonde simulée sur le port local 18443.

### Base de recette jetable uniquement

Les scripts `fixture.py`, `recette_proxbox.py` et `recette_django.py` créent des données et sont réservés à une base neuve. Le nom doit commencer par `lab` et l’hôte PostgreSQL être `127.0.0.1`. Isoler aussi les files Redis et les accès sortants. Préparer une configuration Django de test avec `testserver` dans les hôtes, un pepper factice et Topology Views. Activer ensuite les deux plugins avec les modes automatiques Proxbox désactivés pour la phase de tests API. Ne jamais utiliser un compte ou un secret réel.

```bash
export LAB_DISPOSABLE=1
export NB_RELEASE=/opt/recette/netbox
PY="$NB_RELEASE/venv/bin/python"
"$PY" "$NB_RELEASE/netbox/manage.py" migrate --no-input
"$PY" "$NB_RELEASE/netbox/manage.py" shell --interface python < extensions/tests/fixture.py
```

Après activation des deux plugins sur cette même base de test, exécuter dans l’ordre suivant. Les tests créent un opérateur de laboratoire et s’attendent à une base sans destinations préexistantes.

```bash
"$PY" "$NB_RELEASE/netbox/manage.py" migrate --no-input
"$PY" -B extensions/tests/recette_proxbox.py
"$PY" -B extensions/tests/recette_django.py
"$PY" -B extensions/tests/recette_sync.py
```

## Conditions restantes avant production

1. Installer le socle sur une VM Debian 13 vierge, réexécuter et comparer les fichiers et services. Restaurer séparément un clone anonymisé de la VM, vérifier les versions, les sorties sur le réseau et les ACL existantes. Conserver un jeu hors VM. Maintenir la pause des mises à jour.
2. Tester Discovery seul, Proxbox seul et les deux ensemble, puis deux installations identiques. Comparer les liens, fichiers, versions, certificats, droits et journaux. Tester un redémarrage complet.
3. Interrompre volontairement une opération sur le clone après sauvegarde. Vérifier `recover`, les versions remises en place, le filtrage, les archives et les témoins métier.
4. Tester le jeton PVE réel de lecture sur le cluster de recette, les trois nœuds, le quorum et les rôles effectifs. Vérifier le refus d’une empreinte invalide, puis la validation explicite par l’administrateur et la lecture via le backend.
5. Contrôler la communication Docker, l’introspection OAuth, la lecture gRPC et le retour du réconciliateur depuis son espace réseau. Autoriser une cible de recette connue, lancer explicitement chaque mode, observer un écart horodaté, arrêter Orb et confirmer l’absence d’application dans NetBox.
6. Importer un échantillon de VM et LXC de test après revue du plan. Contrôler les affectations IP, VRF et MAC, les champs manuels, les câbles et la topologie. Rejouer sans doublon. Valider ensuite le minuteur, l’arrivée d’une VM, la modification humaine d’un champ, la migration, la disparition et le retour d’un VMID.
7. Forcer l’échec d’une mise à jour dans la copie et vérifier le retour automatique de l’ensemble. Tester séparément `rollback` puis `uninstall`, la rétention, les alertes et la reprise des minuteurs. Ne lever la pause du site qu’après ces vérifications.
