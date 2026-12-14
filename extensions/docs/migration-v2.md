# Passer à la 2.0 depuis le déploiement natif ou la branche des extensions

**Version de recette.** Travailler d’abord sur un clone isolé et restaurable. Bloquer les sorties vers les services réels du site depuis ce clone. Les opérations du gestionnaire doivent être exécutées avec des identités et des destinations de recette. Les exemples n’emploient aucune donnée d’exploitation.

## 1. Identifier le point de départ

Conserver le dossier qui a servi au déploiement, sans écraser ses modifications locales. Utiliser une seconde copie complète de la révision 2.0 examinée. Le point Git antérieur du socle est `restore/pre-v2-main-f5e658a`. La branche des extensions avait pour référence `dedfcf9`. Ces références ne sauvegardent ni les données ni les correctifs locaux.

```bash
sudo /usr/local/sbin/netbox-deploy health
sudo readlink -f /opt/netbox-managed/current
sudo systemctl list-timers --all 'netbox-*'
sudo touch /etc/netbox-deploy/pause-auto-update
sudo /usr/local/sbin/netbox-deploy backup
cd /opt/src/netbox-debian
sudo bash netbox-debian.sh detect
sudo bash netbox-debian.sh dry-run
```

Le `dry-run` sans argument doit retrouver l’adresse de `/etc/netbox-deploy/site.env` et ses sources autorisées. Résoudre une incohérence avant de poursuivre. Ne pas initialiser une nouvelle identité pour corriger une erreur de SAN. Si une transaction précédente existe, terminer d’abord sa reprise avec le gestionnaire qui l’a commencée.

- **Socle natif seul**. Après contrôle de l’identité et de la liste d’accès, appliquer `sudo bash netbox-debian.sh install` pour mettre le lanceur à niveau. Vérifier `health`, Topology Views s’il existe et un échantillon de l’inventaire. Pour ajouter les modules, reprendre le [tutoriel 8](../../README.md#8-ajouter-proxbox-et-netbox-discovery).
- **Extensions déjà gérées**. Laisser en place `site.toml`, les contraintes, `installed.json`, les secrets et les marqueurs d’approbation. Ne pas relancer `init`. Avec l’ancien lanceur, arrêter Orb s’il fonctionne, puis prendre le jeu coordonné indiqué ci-dessous.
- **Module installé manuellement sans manifeste**. L’adoption automatique est refusée. Identifier les propriétaires des comptes, destinations et données sur le clone avant tout retrait. Ne pas fabriquer de manifeste.

```bash
sudo /usr/local/sbin/netbox-deploy extensions status
sudo /usr/local/sbin/netbox-deploy extensions discovery-stop
sudo /usr/local/sbin/netbox-deploy extensions backup
```

Omettre `discovery-stop` si Discovery est absent. Relever l’ID du jeu. Conserver hors VM, sous protection, une image restaurable de la VM, le code des versions, les deux environnements Python, les certificats, les secrets, les fichiers de site externes et le stockage persistant. Prévoir de la place pour les copies de retour. Vérifier une restauration sur un réseau isolé avant toute opération irréversible.

## 2. Traiter les quatre corrections locales

Les anciennes modifications concernent trois chemins de communication PVE et la génération de la configuration Hydra. Sur une VM corrigée à la main, préserver leur copie dans la sauvegarde privée. Ne recopier aucun de ces fichiers dans la nouvelle distribution.

| Élément modifié localement | Procédure avec la 2.0 |
| --- | --- |
| `manager.py`, `tls_test()` | Tester la chaîne en mode strict. Si le refus est bien le code 92, suivre la [procédure de confiance](../../README.md#91-gérer-la-confiance-pve-sous-python-313). |
| `common.py`, `request()` | Le même réglage couvre les GET PVE. Les autres communications restent strictes. Ne modifier aucun paramètre SSL global. |
| `proxmox_sdk/sdk/backends/https.py` | Conserver le venv précédent pour la reprise. Un SDK modifié échoue au contrôle de source. `configure` prépare alors un venv indépendant depuis le verrou et utilise le lanceur contrôlé. Ne jamais éditer le nouveau paquet. |
| `render.py`, configuration Hydra | Le gestionnaire applique le réglage commun pris en charge par la version retenue, vérifie les ports 4444 et 4445 et réutilise les clients existants. Ne pas modifier le Compose généré. |

Comparer `site.toml` au [modèle](../config/site.example.toml) sans le remplacer. Pour reprendre prudemment, conserver `sync.enabled = false` ou omettre la section. Conserver les ID déjà connus et les contrôles de cluster et de nombre de nœuds. En compatibilité, inscrire la CA dédiée et son empreinte **avant** les sections TOML. Ne supprimer ni les destinations ni la clé de chiffrement. Sur les anciennes VM créées avec le seul marqueur `pve-inventory`, expliciter l’association VMID vers ID NetBox avant d’autoriser le mode intégral. Le gestionnaire ne déduit pas la propriété de leurs champs.

## 3. Appliquer la nouvelle révision

```bash
cd /opt/src/netbox-debian
sudo bash netbox-debian.sh extensions check
sudo bash netbox-debian.sh extensions dry-run
sudo bash netbox-debian.sh extensions configure
```

La dernière commande distribue le code depuis le dépôt, conserve une copie du lanceur natif remplacé et utilise le verrou commun. Lors du premier passage sans empreintes par composant, elle vérifie les dépendances de la version courante. Une configuration inchangée du cœur peut conserver NetBox et son venv. Prévoir toutefois la remise à niveau du backend, de la passerelle et de Diode. Un changement de socle, de module ou de verrou peut imposer une reconstruction avec gel. Un échec de vérification impose de diagnostiquer l’écart.

**Code 3**. Examiner `targets.review.json` et faire déposer le fichier `targets.approved.json` validé par l’administrateur selon la [section 8.6](../../README.md#86-installer-et-approuver). La modification de la politique CA change le document. Relancer `sudo /usr/local/sbin/netbox-deploy extensions configure`. Une VM qui détient déjà le jeton PVE n’a pas à le régénérer. La VM gère le jeton NetBox v2.

## 4. Contrôler et ouvrir progressivement

```bash
sudo /usr/local/sbin/netbox-deploy extensions versions
sudo /usr/local/sbin/netbox-deploy extensions health
sudo /usr/local/sbin/netbox-deploy extensions configure
sudo /usr/local/sbin/netbox-deploy extensions metrics
sudo /usr/local/sbin/netbox-deploy extensions check-update
```

Vérifier que le second passage ne reconstruit rien. Comparer les plugins, VM, interfaces, câbles, VRF et champs témoins. Pour Proxbox, prendre une nouvelle sauvegarde coordonnée et vérifier le décompte des deux API. Prévisualiser d’abord un lot limité, tester son rejeu puis [autoriser le périmètre choisi](../../README.md#92-passer-de-la-prévisualisation-à-linventaire-périodique). Confirmer sur le clone qu’une nouvelle VM éligible arrive sans doublon. Pour Discovery, lancer une politique limitée à une cible de recette autorisée, vérifier les écarts et l’arrêter. Retirer la pause des mises à jour seulement après qualification du site et si elle n’existait pas auparavant.

## 5. Revenir en arrière

- Si une configuration ciblée échoue, vérifier le retour des fichiers et services concernés. Le gestionnaire garde ses points de contrôle sous `/var/backups/netbox-integrations/components`. La base PostgreSQL reste en place pour ce type d’incident. Si l’échec a précédé la transaction, corriger la configuration d’entrée ou redistribuer la révision antérieure avec son dossier complet.
- Si une transaction reste ouverte, utiliser `sudo /usr/local/sbin/netbox-deploy extensions recover`. Préserver les quarantaines, les versions et les journaux. Contrôler le fichier de site utilisé, restauré tel qu’il était à l’instant de la sauvegarde.
- Une restauration intégrale volontaire remplace les données postérieures au jeu retenu. Appliquer la [procédure de retour](exploitation.md#restaurer-et-désinstaller) avec l’ID relevé en étape 1, ou restaurer l’image hors VM si les chemins de version ont changé. Un retour Git seul ne restaure aucune donnée. Vérifier ensuite les autorisations de synchronisation et de découverte avant de reconnecter le clone.
