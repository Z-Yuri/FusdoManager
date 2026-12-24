"""
Script de compilation automatisé pour Fusdo Manager (mode dossier --onedir).

Avantages par rapport à l'ancien mode --onefile :
- Démarrage instantané sans décompression dans %TEMP%\\_MEIxxxxxx à chaque ouverture
- Réduction massive de la surcharge d'analyse heuristique en temps réel de Windows Defender
- Vérification stricte qu'aucune ancienne instance de FusdoManager.exe n'est verrouillée avant le build
"""

import os
from pathlib import Path
import shutil
import sys
import PyInstaller.__main__


def _ensure_not_locked(file_path: Path) -> None:
    """Vérifie qu'un exécutable existant peut être remplacé (échoue explicitement s'il est en cours d'exécution)."""
    if not file_path.exists():
        return
    try:
        with open(file_path, "a+b"):
            pass
    except PermissionError:
        print("==================================================", file=sys.stderr)
        print(f" ERREUR : Le fichier '{file_path}' est verrouillé !", file=sys.stderr)
        print(" Fermez d'abord FusdoManager.exe avant de recompiler.", file=sys.stderr)
        print("==================================================", file=sys.stderr)
        sys.exit(1)


def build() -> None:
    print("==================================================")
    print("   Compilation de Fusdo Manager (--onedir .exe)   ")
    print("==================================================")

    base_dir = Path(__file__).resolve().parent
    exe_name = "FusdoManager"
    dist_root = base_dir / "dist"
    legacy_onefile_exe = dist_root / f"{exe_name}.exe"
    onedir_folder = dist_root / exe_name
    onedir_exe = onedir_folder / f"{exe_name}.exe"
    build_path = base_dir / "build"
    spec_file = base_dir / f"{exe_name}.spec"

    # 1. Vérification stricte qu'aucun ancien binaire n'est ouvert
    _ensure_not_locked(legacy_onefile_exe)
    _ensure_not_locked(onedir_exe)

    # 2. Suppression propre de l'ancien binaire --onefile obsolète s'il existe encore
    if legacy_onefile_exe.is_file():
        legacy_onefile_exe.unlink()
        print(f"Ancien exécutable onefile supprimé : {legacy_onefile_exe}")

    if onedir_folder.is_dir():
        shutil.rmtree(onedir_folder)

    if build_path.is_dir():
        shutil.rmtree(build_path)

    args = [
        str(base_dir / "main.py"),
        f"--name={exe_name}",
        "--onedir",
        "--windowed",
        "--noconfirm",
        "--clean",
        "--uac-admin",
        "--exclude-module=customtkinter",
        "--exclude-module=pynput",
        "--exclude-module=PIL",
        "--exclude-module=matplotlib",
        "--exclude-module=numpy",
        "--exclude-module=pandas",
        "--exclude-module=scipy",
        "--exclude-module=psutil",
        "--exclude-module=sqlite3",
        "--exclude-module=unittest",
        "--exclude-module=pydoc",
        "--exclude-module=xmlrpc",
    ]

    print("Lancement de PyInstaller...")
    PyInstaller.__main__.run(args)

    # Nettoyage des fichiers temporaires de build
    if build_path.is_dir():
        shutil.rmtree(build_path, ignore_errors=True)
    if spec_file.is_file():
        spec_file.unlink(missing_ok=True)

    if onedir_exe.is_file():
        total_bytes = sum(p.stat().st_size for p in onedir_folder.rglob("*") if p.is_file())
        size_mb = total_bytes / (1024 * 1024)
        print("==================================================")
        print(" SUCCÈS : Dossier exécutable généré et nettoyé !")
        print(f" Exécutable : {onedir_exe}")
        print(f" Taille totale du dossier : {size_mb:.2f} Mo")
        print("==================================================")
    else:
        print("ERREUR : L'exécutable généré est introuvable dans dist/FusdoManager/", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    build()
