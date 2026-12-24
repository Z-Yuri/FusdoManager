"""
Fusdo Manager — Synchronisation multi-comptes Dofus Unity sous Windows 11.

Architecture native Win32 & Python stdlib (zéro dépendance externe au runtime) :
- Capture souris asynchrone via Win32 Raw Input (WM_INPUT) sans hook bloquant WH_MOUSE_LL
- Désactivation complète de la capture souris lorsque le script est en pause
- Bascule rapide de fenêtres et injection SendInput avec timer haute résolution borné
- Interface légère tkinter.ttk thème sombre Windows 11 (0 % CPU et 0 timer au repos)
"""

__version__ = "3.0.0"
