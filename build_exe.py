"""
Compile Fusdo Manager en un exécutable unique et autonome : FusdoManager_v3.exe.

Le fichier est créé à la racine du projet, d'où il est versionné et téléchargeable depuis GitHub.
Il embarque Python et l'interface : rien d'autre n'est nécessaire sur le PC.
"""

import os
from pathlib import Path
import sys
import tempfile

import PyInstaller.__main__

EXE_NAME = "FusdoManager_v3"
EXCLUDED_MODULES = (
    "customtkinter",
    "pynput",
    "PIL",
    "matplotlib",
    "numpy",
    "pandas",
    "scipy",
    "psutil",
    "sqlite3",
    "unittest",
    "pydoc",
    "xmlrpc",
)


def _ensure_not_locked(file_path: Path) -> None:
    """Échoue explicitement si l'exécutable à remplacer est en cours d'utilisation."""
    if not file_path.exists():
        return
    try:
        with open(file_path, "a+b"):
            pass
    except PermissionError:
        sys.exit(f"ERREUR : fermez d'abord {file_path.name} avant de recompiler.")


def build() -> None:
    base_dir = Path(__file__).resolve().parent
    icon = base_dir / "assets" / "icon.ico"
    target = base_dir / f"{EXE_NAME}.exe"
    _ensure_not_locked(target)

    # Compilation dans un dossier temporaire du projet : l'exécutable actuel n'est remplacé qu'en cas de succès
    with tempfile.TemporaryDirectory(prefix="build_", dir=base_dir, ignore_cleanup_errors=True) as tmp:
        PyInstaller.__main__.run(
            [
                str(base_dir / "main.py"),
                f"--name={EXE_NAME}",
                "--onefile",
                "--windowed",
                "--noconfirm",
                f"--icon={icon}",
                f"--add-data={icon}{os.pathsep}assets",
                f"--distpath={tmp}/dist",
                f"--workpath={tmp}/work",
                f"--specpath={tmp}",
                *(f"--exclude-module={name}" for name in EXCLUDED_MODULES),
            ]
        )
        os.replace(Path(tmp) / "dist" / target.name, target)

    print(f"SUCCÈS : {target} ({target.stat().st_size / (1024 * 1024):.1f} Mo)")


if __name__ == "__main__":
    build()
