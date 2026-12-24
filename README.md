# Fusdo Manager — Auto-Follow Multi-Comptes Dofus Unity (Windows 11)

Utilitaire natif ultra-léger de synchronisation multi-comptes (jusqu'à **8 fenêtres**) pour **Dofus Unity** sous **Windows 11**, écrit exclusivement avec la bibliothèque standard Python et l'API Win32 native (`0` dépendance externe à l'exécution).

---

## Architecture & Performances Système

- **Zéro hook bloquant `WH_MOUSE_LL` (`pynput` supprimé)** : utilise **Win32 Raw Input (`WM_INPUT`)** asynchrone sur une fenêtre message-only (`HWND_MESSAGE`). Le noyau Windows ne bloque jamais votre curseur matériel ni DWM sur le GIL ou le Garbage Collector Python.
- **Coupure totale en Pause** : dès que le script est mis en pause (`F1`..`F12` ou bouton UI), `RegisterRawInputDevices(RIDEV_REMOVE)` déconnecte intégralement l'écoute souris auprès de Windows (`0` message souris reçu).
- **0,00 % CPU au repos** : interface native `tkinter.ttk` thème sombre Windows 11 sans aucun timer `.after()` périodique en arrière-plan, et résolution timer `1 ms` activée uniquement pendant les quelques centaines de millisecondes d'une réplication effective.
- **Aucun Leader fixe** : cliquez depuis **n'importe quelle fenêtre Dofus active**, elle sert instantanément de source et toutes les autres fenêtres actives répliquent l'action.

---

## Modes de Réplication

1. **Déplacement dispersé** (`Ctrl + Clic` par défaut) : répartit les suiveurs sur des cellules isométriques adjacentes distinctes sans jamais cliquer sur la case du personnage source, sans empilement sur les bords et sans déborder dans le HUD (barre de sorts / chat).
2. **Changement de carte / Interaction exacte** (`Alt + Clic` par défaut) : projette proportionnellement le clic au même point relatif exact (avec micro-randomisation bornée), quelle que soit la résolution de chaque écran (FHD, QHD, 4K, 21:9).
3. **Série de clics** (`Tab + Clics` par défaut) : maintenez la touche, enchaînez plusieurs clics sur la fenêtre source, puis relâchez la touche pour rejouer toute la séquence en round-robin sur les suiveurs. Vos pauses entre clics sont conservées, jusqu'au plafond « Pause série » (0,5 à 5 s).

Si la fenêtre d'un personnage ne peut pas être activée, son clic n'est **pas** envoyé et la bannière l'indique. Un clic fait pendant une réplication en cours est ignoré et signalé.

---

## Utilisation

### Option 1 : Lancer depuis Python (aucun package tiers requis)
```powershell
py main.py
```

### Option 2 : Compiler et lancer l'exécutable autonome (`--onedir`)
```powershell
py -m pip install -r requirements.txt
py build_exe.py
```
Lancez ensuite :
```text
dist\FusdoManager_v3\FusdoManager_v3.exe
```
Le dossier `FusdoManager_v3` doit rester entier : l'exécutable a besoin de `_internal`.

L'application ne demande plus les droits administrateur. Si Dofus est lui-même lancé en administrateur, la bannière vous invite à relancer Fusdo Manager de la même façon.

### Tests
```powershell
py tests/test_app.py
```

---

## Configuration & Journaux

- **Personnages mémorisés** : l'ordre et la case « Actif » sont retrouvés au prochain lancement, par nom de personnage.
- **Configuration persistante atomique** : `%APPDATA%\FusdoManager\config.json` (importe automatiquement un éventuel ancien `config_v2.json` au premier lancement).
- **Journaux rotatifs** : `%APPDATA%\FusdoManager\fusdo_manager.log` (limité à `512 Ko × 2`).
- **Anti-conflit automatique** : changer une touche combo dans l'interface permute automatiquement toute touche déjà utilisée par un autre mode afin d'éviter tout conflit silencieux. La touche globale Pause (`F1` à `F12`) est ré-enregistrée à chaud auprès de Windows.
