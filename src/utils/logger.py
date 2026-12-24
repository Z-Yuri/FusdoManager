"""
Configuration centralisée du système de journalisation (logging) pour Fusdo Manager.
Écrit les erreurs et avertissements dans %APPDATA%\\FusdoManager\\fusdo_manager.log
avec rotation automatique afin d'éviter toute croissance disque infinie.
"""

import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path


def get_app_data_dir() -> Path:
    """Retourne le dossier persistant de l'application dans %APPDATA%\\FusdoManager."""
    appdata = os.environ.get("APPDATA")
    if appdata:
        base = Path(appdata) / "FusdoManager"
    else:
        base = Path.home() / ".fusdo_manager"
    try:
        base.mkdir(parents=True, exist_ok=True)
    except OSError:
        base = Path.cwd()
    return base


def setup_logging(level: int = logging.INFO) -> logging.Logger:
    """Initialise le logger racine `fusdo` avec un RotatingFileHandler borné."""
    logger = logging.getLogger("fusdo")
    if logger.handlers:
        return logger

    logger.setLevel(level)
    logger.propagate = False

    log_path = get_app_data_dir() / "fusdo_manager.log"
    formatter = logging.Formatter(
        fmt="%(asctime)s [%(levelname)s] %(threadName)s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    try:
        file_handler = RotatingFileHandler(
            log_path,
            maxBytes=512 * 1024,
            backupCount=2,
            encoding="utf-8",
        )
        file_handler.setFormatter(formatter)
        logger.addHandler(file_handler)
    except OSError:
        logger.addHandler(logging.NullHandler())

    return logger


def get_logger(name: str) -> logging.Logger:
    """Retourne un sous-logger `fusdo.<name>`."""
    setup_logging()
    return logging.getLogger(f"fusdo.{name}")
