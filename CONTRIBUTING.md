# Contribuer à QR Forensic

Merci de votre intérêt pour le projet.

## Installation de développement

```powershell
py -3 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[test]"
```

## Vérifications

Avant de proposer une modification :

```powershell
python -m compileall -q src tests
python -m unittest discover -s tests -v
```

Conservez les traitements lourds hors du thread Tkinter et transmettez leurs
résultats à l’interface par les files de messages existantes. Toute modification
du format de projet doit rester compatible avec les fichiers JSON antérieurs.

## Proposition de modification

1. créez une branche dédiée ;
2. ajoutez ou adaptez les tests concernés ;
3. mettez à jour le README et le changelog si le comportement visible change ;
4. ouvrez une pull request en décrivant le problème, la solution et les tests réalisés.

Le code doit rester compatible avec Python 3.11 et 3.12 sous Windows.
