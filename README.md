# Fusdo Manager v3

Petit logiciel Windows qui reproduit vos clics d'une fenêtre **Dofus Unity** sur vos autres personnages (jusqu'à 8 fenêtres).

> **Attention :** les outils qui dupliquent ou automatisent les clics peuvent être contraires aux conditions d'utilisation d'Ankama et entraîner une sanction. Vérifiez-les avant usage ; vous utilisez ce logiciel à vos risques.

## Où trouver l'exécutable

```text
dist\FusdoManager_v3\FusdoManager_v3.exe
```

Le dossier `dist` n'est pas stocké dans ce dépôt. Pour le générer après avoir téléchargé le code (Windows et Python 3.14 recommandés) :

```powershell
py -m pip install -r requirements.txt
py build_exe.py
```

Gardez le dossier `FusdoManager_v3` **entier** : l'exécutable a besoin du dossier `_internal` placé à côté de lui.

Pour lancer le logiciel sans le compiler : `py main.py` (aucun paquet à installer).

## Démarrage rapide

1. Ouvrez vos fenêtres Dofus et connectez vos personnages.
2. Lancez `FusdoManager_v3.exe`, puis cliquez sur **Scanner / Rafraîchir**.
3. Cochez **Actif** pour les personnages à synchroniser.
4. Vérifiez chaque personnage avec **Test Clic** (un vrai clic est envoyé au centre de sa fenêtre).
5. Jouez depuis n'importe quelle fenêtre active avec les touches ci-dessous.

| Action | Touche par défaut | Effet sur les autres personnages |
|---|---|---|
| Déplacement | `Ctrl` + clic | Ils vont sur des cases voisines de la vôtre |
| Changement de carte, interaction | `Alt` + clic | Ils cliquent au même endroit |
| Série de clics | Maintenir `Tab`, cliquer, relâcher | Toute la série est rejouée au relâchement |
| Pause / reprise | `F1` | Coupe ou réactive le logiciel |

Toutes les touches se changent en bas de la fenêtre.

## Réglages

- **Dispersion** : distance entre les personnages lors d'un déplacement (1 à 3 cases).
- **Bascule** : attente après chaque changement de fenêtre (50 à 1000 ms). À augmenter si des clics se perdent.
- **Pause série** : durée maximale conservée entre deux clics d'une série (0,5 à 5 s).

L'ordre des personnages et la case « Actif » sont mémorisés.

## En cas de problème

| Message ou symptôme | Solution |
|---|---|
| Aucune fenêtre détectée | Connectez vos personnages, puis **Scanner / Rafraîchir** |
| « Clic non envoyé à… » | La fenêtre n'a pas pu passer devant : augmentez **Bascule** |
| « Clic ignoré… » | Attendez la fin de la réplication en cours |
| « Dofus tourne en administrateur » | Lancez aussi Fusdo Manager en administrateur |
| « F1 déjà utilisé » | Choisissez une autre touche **Pause On/Off** |

Réglages et journal : `%APPDATA%\FusdoManager` (`config.json` et `fusdo_manager.log`).

## Pour les développeurs

Python standard et API Win32 uniquement ; PyInstaller ne sert qu'à la compilation.

- `src/core` : envoi des clics, fenêtres, dispersion, API Win32
- `src/input` : capture souris et clavier (Raw Input), raccourci global
- `src/gui` : interface tkinter
- `src/utils` : configuration et journal

```powershell
py tests/test_app.py
```
