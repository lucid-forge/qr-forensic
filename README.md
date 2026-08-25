# QR Forensic

![Python 3.11–3.12](https://img.shields.io/badge/Python-3.11%20%7C%203.12-3776AB?logo=python&logoColor=white)
![Licence MIT](https://img.shields.io/badge/licence-MIT-green)
![Statut bêta](https://img.shields.io/badge/statut-bêta-orange)

Application de bureau locale pour reconstruire et décoder des QR Codes endommagés
à partir de photos dégradées, déformées ou partiellement illisibles.

QR Forensic prend en charge les **versions QR 1 à 4** (21 × 21 à 33 × 33
modules), détecte automatiquement la version et conserve un réglage manuel lorsque
le cadrage est ambigu. Les images restent sur la machine de l’utilisateur.

## Fonctionnalités

- import PNG, JPEG, BMP, TIFF et WebP ;
- détection des marqueurs et correction de perspective automatique ou manuelle ;
- détection automatique du format V1, V2, V3 ou V4 ;
- correction tonale couleur, niveaux de gris, contraste et netteté ;
- optimisation du seuil gris et de la marge d’échantillonnage ;
- édition des cellules avec annulation et rétablissement ;
- recherche parallèle des variantes les plus probables ;
- moteur Reed–Solomon multi-blocs, Chase et GMD ;
- cartes de confiance et d’erreurs par codeword ;
- sauvegarde de projet JSON et export PNG.

## Formats pris en charge

| Version | Grille | Codewords | Particularité |
|---:|---:|---:|---|
| 1 | 21 × 21 | 26 | sans motif d’alignement |
| 2 | 25 × 25 | 44 | un motif d’alignement |
| 3 | 29 × 29 | 70 | jusqu’à deux blocs Reed–Solomon |
| 4 | 33 × 33 | 100 | jusqu’à quatre blocs Reed–Solomon |

Le menu **Type / grille** affiche directement cette résolution en modules dans
chaque choix, par exemple `Version 3 — 29×29`.

Après l’alignement automatique, l’image rectifiée devient la nouvelle base de
travail : les poignées colorées repartent de ses coins et permettent une retouche
fine sans manipuler de nouveau le repère de l’image importée.

Les quatre niveaux de correction L, M, Q et H sont gérés. À chaque nouvel import,
le sélecteur revient sur **Auto**. L’étape **Aligner** propose alors explicitement
la version détectée, sélectionne V1–V4 et adapte immédiatement la grille. En cas de
faible confiance, la proposition est signalée et peut être remplacée manuellement.

## Installation sous Windows

Prérequis : Windows 10 ou 11, Python 3.11 ou 3.12 et Tkinter.

Clonez ou téléchargez le dépôt, puis double-cliquez sur `launch_qr_forensic.cmd`
(ou `launch_qr_forensic.bat`).

Installation manuelle :

```powershell
py -3 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python run_qr_forensic.py
```

Installation comme paquet :

```powershell
python -m pip install -e .
qr-forensic
```

## Parcours de travail

La surbrillance du menu indique uniquement l’action sur laquelle l’utilisateur a
cliqué. Le texte d’aide peut recommander l’étape suivante sans l’activer visuellement.

1. **Importer** charge l’image sans lui appliquer silencieusement une correction.
2. **Aligner** détecte les marqueurs, la version et redresse la perspective.
3. **Corriger** choisit le traitement tonal le plus adapté.
4. **Analyser** optimise le seuil et la marge, puis mesure les modules.
5. **Rechercher** explore en masse les variantes probables.
6. **Intelligent** applique Reed–Solomon, Chase et GMD.
7. **Auto** enchaîne le parcours tant que les contrôles de qualité sont suffisants.

Des messages d’activité indiquent les traitements non immédiats. **Reset** remet
l’application dans son état initial.

Après une première analyse, toute modification manuelle du **seuil gris** ou de la
**marge cellule** recalcule automatiquement les modules blancs, noirs et incertains.
Le recalcul est légèrement temporisé pour rester fluide pendant le déplacement du curseur.
Un compteur sous les curseurs affiche les quantités noires, blanches et incertaines.
Le moteur **Intelligent** utilise cette matrice actualisée et les corrections manuelles.
Si un décodage était déjà lancé, il est arrêté car son ancienne matrice est devenue
obsolète ; il suffit ensuite de le relancer.

Le mode intelligent étendu teste également un voisinage borné de neuf couples
seuil/marge : valeur courante, seuil ±8, marge ±1 et quatre variantes diagonales.
Ces échantillonnages sont combinés aux formats QR, aux biais probabilistes et aux
stratégies Reed–Solomon, sans lancer une exploration exhaustive incontrôlée.

### Fenêtre Intelligent

- **Intelligent normal** teste rapidement la grille courante sur les huit formats
  les mieux classés ;
- **Intelligent avancé** combine les seuils/marges voisins, les biais et les 32
  formats ; les passes rapides restent larges, puis les corrections coûteuses sont
  réservées aux formats les mieux classés ;
- le tableau de bord affiche le pourcentage, l’étape active, le format, la vitesse,
  le temps restant et le nombre de candidats ;
- le graphique bleu représente l’avancement et la courbe verte le meilleur score
  de plausibilité obtenu en direct ;
- **Arrêter** interrompt proprement l’exploration en cours.

La partie droite reste réservée au tableau **Confiance des codewords**. Les lignes
sont colorées en rouge, orange ou vert selon leur fiabilité, tandis que les cartes
compactes restent visibles à gauche.

La case **Carte des codewords animée (1 s)** active une vue limitée à un
rafraîchissement par seconde : bleu pour le codeword testé, orange pour un effacement
et violet pour une inversion Chase. Elle reste désactivée par défaut afin de préserver
au maximum les ressources.

Le bouton **Intelligent** du parcours ouvre cette fenêtre sans démarrer de calcul,
afin de laisser le choix entre Normal et Avancé. Le parcours **Auto** lance quant à
lui directement le mode avancé lors de sa dernière étape.

Les actions **Rechercher** et **Intelligent** restent désactivées tant que l’étape
**Analyser** n’a pas produit une matrice valide. Elles sont de nouveau verrouillées
si l’image, la grille, le seuil ou la marge invalide cette analyse.

Les actions **Aligner**, **Corriger** et **Analyser** sont verrouillées ensemble dès
qu’un de ces traitements est actif. Elles redeviennent disponibles à la fin ou après
un arrêt, ce qui empêche deux optimisations concurrentes de modifier la même image.

La préparation des variantes est exécutée hors du thread graphique. Les profondeurs
successives reprennent après les essais déjà effectués au lieu de les recalculer, et
le moteur cède régulièrement du temps à l’interface pour préserver sa réactivité.

Les opérations longues affichent également un encart central animé indiquant le
traitement en cours. L’encart disparaît automatiquement lorsque l’étape est terminée.
Fermer la fenêtre des tentatives — avec sa croix ou **Fermer et arrêter** — annule
également la recherche en masse et masque immédiatement cet encart.

## Manipulation de l’image

Après le cadrage, les poignées restent utilisables même après l’ajustement automatique :

| Couleur | Fonction |
|---|---|
| Rouge | déformer un coin de perspective |
| Bleue | déplacer l’image |
| Violette | faire pivoter l’image |
| Verte | agrandir ou réduire l’image |

La molette contrôle le zoom. **Rapatrier les poignées hors cadre** replace le
quadrilatère visible sans supprimer l’image.

Les points d’ancrage appliquent une influence progressive de type marionnette : le
déplacement est maximal au centre puis s’atténue sans bord circulaire visible. Le
réglage **Influence douce px** contrôle l’étendue de cette déformation.

## Visualisations

La carte de confiance colore les modules selon la fiabilité de leur mesure. La
carte des erreurs par codeword, activable par une case à cocher, localise les
octets incertains, effacés, corrigés ou ciblés par une hypothèse intelligente.

Dans la fenêtre principale, les panneaux **Recherche** et **Résultat** sont placés
côte à côte sous le QR. La colonne droite est réservée aux réglages, aux ancrages et
à l’édition afin de limiter le défilement vertical et la largeur nécessaire.

## Contrôles manuels

- clic gauche : forcer un module noir ;
- clic droit : forcer un module blanc ;
- `Maj` + clic : revenir à l’analyse automatique ;
- `Ctrl` + `Z` / `Ctrl` + `Y` : annuler / rétablir ;
- flèches : déplacer l’image ;
- `Ctrl` + flèches : déplacer le coin sélectionné ;
- `Échap` : annuler l’interaction active.

## Architecture

```text
qr-forensic/
├── .github/workflows/tests.yml
├── src/qr_forensic/
│   ├── app.py             # interface et parcours
│   ├── imaging.py         # cadrage, correction et échantillonnage
│   ├── qr_spec.py         # spécifications QR V1 à V4
│   ├── qr_structure.py    # motifs fixes et parcours générique
│   ├── qr_codec.py        # format, interleaving et Reed–Solomon
│   ├── search.py          # recherche parallèle
│   └── project.py         # persistance validée
├── tests/test_core.py
├── CHANGELOG.md
├── CONTRIBUTING.md
├── LICENSE
└── pyproject.toml
```

## Tests

```powershell
python -m pip install -e ".[test]"
python -m compileall -q src tests
python -m unittest discover -s tests -v
```

La suite vérifie notamment les 16 combinaisons des versions 1 à 4 avec les niveaux
L, M, Q et H. GitHub Actions l’exécute sous Python 3.11 et 3.12 sur Windows.

## Limites connues

- les QR versions 5 et suivantes, Micro QR et rMQR ne sont pas encore gérés ;
- une occultation dépassant la capacité Reed–Solomon reste irrécupérable ;
- un QR fortement tronqué peut nécessiter un alignement ou une version manuelle ;
- la recherche combinatoire peut être longue sur une image très ambiguë.

## Contribution et licence

Consultez [CONTRIBUTING.md](CONTRIBUTING.md) et [CHANGELOG.md](CHANGELOG.md).
Le projet est distribué sous [licence MIT](LICENSE).
