# Journal des modifications

## 2.1 — 14 décembre 2026, en recette

Évolution incrémentale de `7240e9b` sur `main`. Le point de restauration `restore/pre-v2.1-main-7240e9b` conserve le code de départ. Aucune version stable.

- Nouvelle commande `extensions inventory`, fichier complémentaire facultatif et migration sans écrasement. Toutes les catégories sont désactivées initialement. Les politiques V2 restent limitées à leur périmètre antérieur.
- Prévisualisations ciblées ou globales, exports JSON et CSV, empreintes de plan et de politique distinctes. Registre de propriété et d’observations, conflits, compteurs, reprise et suspension avec le minuteur existant.
- Adresses invitées QEMU et LXC, gestion des masques, corroboration et priorités explicites. Disques natifs, volumes techniques, changements de contrôleur, croissance et déplacements vérifiables.
- VRF, préfixes, VLAN et associations contextualisés. Relevés physiques autorisés, lecture Diode limitée, confirmation bidirectionnelle des voisins et création de câbles sous autorisation séparée.
- Extension du contrôle des données lors des mises à jour aux disques, préfixes et VLAN. Nouveaux scénarios de tests. Lire le [tutoriel](README.md#premier-peuplement-complet-de-netbox), les [limites](extensions/docs/inventaire-21.md) et le [rapport](extensions/docs/validation-21.md).

## 2.0 — 14 décembre 2026, candidate en recette

Évolution du script natif et de la branche des extensions. Aucun tag stable. Lire la [migration](extensions/docs/migration-v2.md) et le [rapport de validation](extensions/docs/validation.md) avant déploiement.

### Changements pour l’exploitation

- Un seul point d’entrée Bash. Détection locale, priorité à l’identité conservée, contrôles et simulation du socle. Le démarrage sur VM vierge vise le commit retenu de NetBox 4.7.7. Les installations existantes conservent leur version lors de `install`.
- Extensions facultatives, conservation des exigences et de Topology Views. Vérification des installations existantes, plan par composant, réutilisation des images et de l’environnement API vérifiés. Retour de configuration sans permutation de la base métier en cas d’erreur sur une opération ciblée.
- Sauvegarde native avant bascule, reprise du socle, conservation des quarantaines, statistiques PostgreSQL. Veille des paquets et des applications. Admission contrôlée des correctifs NetBox sous verrou existant, calendrier configurable et métriques JSON.
- Import Proxmox par politique approuvée. Sélection intégrale, par liste, plages, exclusions et tags. Fréquence initiale de cinq minutes après autorisation. Gestion des associations, des champs modifiés manuellement et des conflits par invité. Aucun droit d’écriture PVE.
- Périmètres et calendriers Orb distincts. Aucune découverte à l’installation. Pas d’application automatique des propositions Diode.
- Contrôles de secrets sur historique et index, exemples fictifs, tests de régression et scénarios intégrés de laboratoire.

### Corrections de terrain

1. Sonde PVE et compatibilité X.509 92 optionnelle, limitée à l’autorité et à la cible configurées.
2. Même règle pour le transport HTTPS de lecture PVE. Diagnostic séparé du DNS, de TLS et des réponses HTTP.
3. Adaptation du backend HTTPS du SDK vérifiée à l’exécution, sans modifier les sources du paquet. Contrôle de la clé, des endpoints, de la disponibilité applicative et de la liste complète des ressources.
4. Activation explicite de TLS dans Hydra, attente des deux interfaces HTTPS et initialisation OAuth idempotente.

### Changement de procédure

Les imports exigent un jeu coordonné vérifié de moins de 36 heures. Le cycle n’interrompt plus l’application pour prendre sa propre sauvegarde. `sync SHA256` approuve un seul lot et `sync-authorize POLICY` les prochains cycles. Une configuration antérieure sans section `sync` reste manuelle. Toute activation sur le cluster entier doit faire l’objet d’une nouvelle revue.
