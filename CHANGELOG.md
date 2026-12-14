# Journal des modifications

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
