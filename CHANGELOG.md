# Journal des modifications

## 3.0.0 — 2026-08-25

- prise en charge des QR Codes versions 1, 2, 3 et 4 ;
- détection automatique de la version pendant l’alignement ;
- sélecteur manuel Auto/V1/V2/V3/V4 en cas de cadrage ambigu ;
- structure QR, parcours des données et visualisations rendus dynamiques ;
- interleaving et correction Reed–Solomon multi-blocs pour les versions 3 et 4 ;
- sauvegarde de la version dans les projets, avec compatibilité des projets V2 ;
- tests fonctionnels sur les 16 combinaisons version/niveau de correction ;
- proposition visible de la version détectée et adaptation automatique de la grille ;
- influence douce des points d’ancrage, sans bord circulaire ;
- sécurisation des changements de version pendant les décodages en arrière-plan ;
- documentation et guide de contribution normalisés pour GitHub ;
- recalcul automatique des cellules et zones incertaines après modification du seuil ou de la marge ;
- moteur intelligent étendu à neuf combinaisons voisines de seuil et de marge ;
- nouvelle fenêtre Intelligent avec modes normal/avancé, progression détaillée et graphique en direct ;
- échantillonnage continu pour rendre seuil et marge réellement interactifs ;
- encart central animé pour les traitements et compteur noir/blanc/incertain ;
- préparation intelligente déplacée hors de l’interface et rafraîchissements graphiques limités ;
- corrections profondes concentrées sur les meilleurs formats, sans répéter les essais précédents ;
- fermeture de la fenêtre des tentatives reliée à l’arrêt effectif de la recherche en masse ;
- surbrillance du parcours limitée à l’action réellement sélectionnée par l’utilisateur ;
- bouton Intelligent transformé en ouverture de la fenêtre de choix Normal/Avancé ;
- actions Rechercher/Intelligent verrouillées avant l’analyse et boutons intelligents plus lisibles ;
- tableau de confiance des codewords déplacé à droite et coloré selon la fiabilité ;
- carte des codewords animée optionnelle avec rafraîchissement limité à une seconde ;
- panneaux Recherche et Résultat déplacés sous l’aperçu QR pour alléger la colonne droite ;
- verrouillage mutuel d’Aligner, Corriger et Analyser pendant leurs traitements.
- résolution en modules affichée pour chaque version dans le menu Type/grille.
- après l’alignement, les poignées de manipulation sont replacées sur l’image rectifiée pour permettre un réglage fin.
- nouvelle identité visuelle et publique : QR Forensic.

## 2.0.0 — 2026-08-25

- nouvelle interface de type studio ;
- parcours unifié Importer → Aligner → Corriger → Analyser → Rechercher → Intelligent ;
- chaîne automatique avec contrôle de qualité ;
- manipulation directe de l’image et de la perspective ;
- carte de confiance et carte des erreurs par codeword ;
- recherche combinatoire et moteur intelligent Reed–Solomon/Chase/GMD ;
- sauvegarde de projet validée et atomique ;
- structure de paquet Python et tests automatisés.
