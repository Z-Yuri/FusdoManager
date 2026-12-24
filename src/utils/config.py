"""
Gestionnaire de configuration persistante JSON pour Fusdo Manager.
- Stockage fiable dans %APPDATA%\\FusdoManager\\config.json (compatible mode Admin)
- Migration transparente d'un éventuel ancien fichier local `config_v2.json`
- Écriture atomique sur disque (fichier temporaire + os.replace)
- Validation stricte des types, bornes et unicité des touches combo
"""

import json
import os
from pathlib import Path
import threading
from typing import Any, Dict, List, Optional, Tuple

from .logger import get_app_data_dir, get_logger

logger = get_logger("config")

VALID_COMBO_KEYS: Tuple[str, ...] = ("Ctrl", "Alt", "Shift", "Tab", "Espace")
VALID_TOGGLE_KEYS: Tuple[str, ...] = tuple(f"F{i}" for i in range(1, 13))

DEFAULT_CONFIG: Dict[str, Any] = {
    "combo_key": "Ctrl",
    "map_change_key": "Alt",
    "sequence_key": "Tab",
    "toggle_key": "F1",
    "spread_radius": 1,
    "switch_settle_ms": 50,
    "click_hold_ms": 8,
    "stagger_ms": 2,
    "sequence_max_pause_ms": 2000,
    "accounts": [],
}

MAX_SAVED_ACCOUNTS = 64


def normalize_combo_key(value: Any, fallback: str) -> str:
    if not isinstance(value, str):
        return fallback
    clean = value.strip().upper()
    mapping = {
        "CTRL": "Ctrl",
        "ALT": "Alt",
        "SHIFT": "Shift",
        "TAB": "Tab",
        "ESPACE": "Espace",
        "SPACE": "Espace",
    }
    for token, canonical in mapping.items():
        if token in clean:
            return canonical
    return fallback


def normalize_toggle_key(value: Any, fallback: str = "F1") -> str:
    if isinstance(value, str):
        clean = value.strip().upper()
        if clean in VALID_TOGGLE_KEYS:
            return clean
    return fallback


def sanitize_accounts(value: Any) -> List[Dict[str, Any]]:
    """Valide la liste `[{"name": str, "active": bool}]` (ordre et état mémorisés des personnages)."""
    result: List[Dict[str, Any]] = []
    seen = set()
    for item in value if isinstance(value, list) else []:
        name = item.get("name") if isinstance(item, dict) else None
        if isinstance(name, str) and name.strip() and name not in seen:
            seen.add(name)
            result.append({"name": name, "active": item.get("active") is not False})
    return result[:MAX_SAVED_ACCOUNTS]


def sanitize_config(raw: Dict[str, Any]) -> Dict[str, Any]:
    """Valide toutes les valeurs et garantit que les 3 touches combo sont distinctes."""
    cfg = DEFAULT_CONFIG.copy()

    move_k = normalize_combo_key(raw.get("combo_key"), DEFAULT_CONFIG["combo_key"])
    map_k = normalize_combo_key(raw.get("map_change_key"), DEFAULT_CONFIG["map_change_key"])
    seq_k = normalize_combo_key(raw.get("sequence_key"), DEFAULT_CONFIG["sequence_key"])

    used = {move_k}
    if map_k in used:
        map_k = next(k for k in VALID_COMBO_KEYS if k not in used)
    used.add(map_k)
    if seq_k in used:
        seq_k = next(k for k in VALID_COMBO_KEYS if k not in used)

    cfg["combo_key"] = move_k
    cfg["map_change_key"] = map_k
    cfg["sequence_key"] = seq_k
    cfg["toggle_key"] = normalize_toggle_key(raw.get("toggle_key"), DEFAULT_CONFIG["toggle_key"])

    try:
        cfg["spread_radius"] = max(1, min(3, int(raw.get("spread_radius", 1))))
    except (TypeError, ValueError):
        cfg["spread_radius"] = 1

    try:
        cfg["switch_settle_ms"] = max(50, min(1000, int(round(float(raw.get("switch_settle_ms", 50))))))
    except (TypeError, ValueError):
        cfg["switch_settle_ms"] = 50

    try:
        cfg["click_hold_ms"] = max(2, min(100, int(round(float(raw.get("click_hold_ms", 8))))))
    except (TypeError, ValueError):
        cfg["click_hold_ms"] = 8

    try:
        cfg["stagger_ms"] = max(0, min(100, int(round(float(raw.get("stagger_ms", 2))))))
    except (TypeError, ValueError):
        cfg["stagger_ms"] = 2

    try:
        pause_ms = int(round(float(raw.get("sequence_max_pause_ms", 2000))))
        cfg["sequence_max_pause_ms"] = max(500, min(5000, pause_ms))
    except (TypeError, ValueError, OverflowError):
        cfg["sequence_max_pause_ms"] = 2000

    cfg["accounts"] = sanitize_accounts(raw.get("accounts"))

    return cfg


class ConfigManager:
    """Charge et enregistre de manière atomique et thread-safe les réglages utilisateur."""

    def __init__(self, filepath: Optional[str | Path] = None):
        self._lock = threading.Lock()
        if filepath is not None:
            self.filepath = Path(filepath)
            self._allow_legacy_migration = False
        else:
            self.filepath = get_app_data_dir() / "config.json"
            self._allow_legacy_migration = True

        self.config: Dict[str, Any] = DEFAULT_CONFIG.copy()
        self.load()

    def _find_legacy_config(self) -> Optional[Path]:
        import sys

        exe_dir = Path(sys.executable).resolve().parent
        candidates = [
            Path.cwd() / "config_v2.json",
            Path.cwd() / "dist" / "config_v2.json",
            exe_dir / "config_v2.json",
            exe_dir.parent / "config_v2.json",
        ]
        for candidate in candidates:
            if candidate.is_file():
                return candidate
        return None

    def load(self) -> Dict[str, Any]:
        """Lit et valide la configuration depuis le disque."""
        with self._lock:
            source_path: Optional[Path] = None
            if self.filepath.is_file():
                source_path = self.filepath
            elif self._allow_legacy_migration:
                legacy = self._find_legacy_config()
                if legacy is not None:
                    source_path = legacy

            if source_path is not None:
                try:
                    with open(source_path, "r", encoding="utf-8") as f:
                        loaded = json.load(f)
                    if isinstance(loaded, dict):
                        self.config = sanitize_config(loaded)
                        if source_path != self.filepath:
                            self._save_unlocked()
                    else:
                        logger.warning("Format JSON invalide dans %s (attendu: objet)", source_path)
                except (OSError, json.JSONDecodeError) as exc:
                    logger.warning("Impossible de charger la configuration %s: %s", source_path, exc)

            return self.config.copy()

    def _save_unlocked(self) -> bool:
        try:
            self.filepath.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = self.filepath.with_suffix(self.filepath.suffix + ".tmp")
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(self.config, f, indent=4, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, self.filepath)
            return True
        except OSError as exc:
            logger.error("Échec de sauvegarde de la configuration dans %s: %s", self.filepath, exc)
            return False

    def save(self) -> bool:
        """Sauvegarde atomiquement les réglages actuels sur le disque."""
        with self._lock:
            return self._save_unlocked()

    def get(self, key: str, default: Any = None) -> Any:
        with self._lock:
            return self.config.get(key, default)

    def set(self, key: str, value: Any) -> bool:
        with self._lock:
            updated = self.config.copy()
            updated[key] = value
            self.config = sanitize_config(updated)
            return self._save_unlocked()

    def update_many(self, values: Dict[str, Any]) -> bool:
        with self._lock:
            updated = self.config.copy()
            updated.update(values)
            self.config = sanitize_config(updated)
            return self._save_unlocked()
