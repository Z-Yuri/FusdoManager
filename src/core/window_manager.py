"""
Gestionnaire thread-safe des fenêtres Dofus Unity pour Fusdo Manager.
Détecte, ordonne et maintient jusqu'à 8 fenêtres Dofus Unity sans course critique inter-threads.
"""

import threading
from typing import Dict, List, Optional, Sequence

from .win32_api import (
    WNDENUMPROC,
    get_client_rect,
    get_window_class_name,
    get_window_monitor_info,
    get_window_process_name,
    get_window_text,
    user32,
)


class DofusAccount:
    """Représente une instance de fenêtre Dofus Unity détectée sous Windows."""

    def __init__(
        self,
        hwnd: int,
        title: str,
        process_name: str,
        class_name: str = "",
        is_active: bool = True,
    ):
        self.hwnd = int(hwnd)
        self.title = title
        self.process_name = process_name
        self.class_name = class_name
        self.is_active = bool(is_active)
        self.character_name, self.character_class = self._parse_title(title)

    def update_title(self, title: str) -> None:
        if title != self.title:
            self.title = title
            self.character_name, self.character_class = self._parse_title(title)

    def _parse_title(self, title: str) -> tuple[str, str]:
        """
        Extrait le nom du personnage et sa classe depuis le titre de la fenêtre.
        Format standard Dofus 3.x : 'Pseudo - Classe - 3.x.x.x - Release'
        """
        parts = [p.strip() for p in title.split(" - ") if p.strip()]
        if len(parts) >= 2:
            return parts[0], parts[1]
        if len(parts) == 1:
            return parts[0], "Inconnu"
        return f"Fenêtre {self.hwnd}", "Dofus"

    def is_alive(self) -> bool:
        """Vérifie si le HWND existe toujours sous Windows."""
        return bool(self.hwnd and user32.IsWindow(self.hwnd))

    def get_rect(self) -> Optional[Dict[str, int]]:
        """Récupère le rectangle client en coordonnées écran."""
        return get_client_rect(self.hwnd)

    def get_screen_format(self) -> str:
        """Identifie le format d'écran du moniteur hébergeant la fenêtre."""
        info = get_window_monitor_info(self.hwnd)
        if info:
            return info["format"]
        rect = self.get_rect()
        if rect:
            return f"{rect['width']}x{rect['height']}"
        return "Inconnu"

    def __repr__(self) -> str:
        role = "ACTIVE" if self.is_active else "MUTED"
        return f"<{role} '{self.character_name}' ({self.character_class}) HWND={self.hwnd}>"


class WindowManager:
    """Centralise la détection et l'accès concurrent sécurisé aux 8 comptes Dofus Unity."""

    MAX_ACCOUNTS = 8
    DOFUS_PROCESS_NAMES = frozenset({"dofus.exe", "dofusretro.exe", "dofus-unity.exe"})
    EXCLUDED_TITLES = frozenset(
        {
            "default ime",
            "msctfime ui",
            "unitysubwindow",
            "zaap",
            "ankama launcher",
            "crashpad",
            "dofus invoker",
            "nv_d3d_win",
            "",
        }
    )

    def __init__(self):
        self._lock = threading.RLock()
        self._accounts: List[DofusAccount] = []
        self._hwnd_map: Dict[int, DofusAccount] = {}

    @property
    def accounts(self) -> List[DofusAccount]:
        """Retourne une copie snapshot thread-safe de la liste ordonnée des comptes."""
        with self._lock:
            return list(self._accounts)

    @accounts.setter
    def accounts(self, items: Sequence[DofusAccount]) -> None:
        """Remplace atomiquement la liste des comptes et l'index HWND."""
        with self._lock:
            limited = list(items)[: self.MAX_ACCOUNTS]
            self._accounts = limited
            self._hwnd_map = {acc.hwnd: acc for acc in limited}

    def scan_windows(self) -> List[DofusAccount]:
        """
        Scanne le bureau Windows hors verrou puis met à jour atomiquement la table des comptes.
        Filtre d'abord par visibilité, titre et dimensions avant d'interroger le processus Win32.
        """
        found_windows: List[tuple[int, str, str, str]] = []

        def enum_window_proc(hwnd, _lparam):
            if not user32.IsWindowVisible(hwnd):
                return True

            title = get_window_text(hwnd).strip()
            if not title or title.lower() in self.EXCLUDED_TITLES:
                return True

            if not user32.IsIconic(hwnd):
                rect = get_client_rect(hwnd)
                if not rect or rect["width"] < 400 or rect["height"] < 300:
                    return True

            proc_name = get_window_process_name(hwnd).lower()
            if proc_name not in self.DOFUS_PROCESS_NAMES:
                return True

            cls_name = get_window_class_name(hwnd)
            if title.lower() == "dofus" and cls_name != "UnityWndClass":
                return True
            found_windows.append((int(hwnd), title, proc_name, cls_name))
            return True

        cb = WNDENUMPROC(enum_window_proc)
        user32.EnumWindows(cb, 0)

        found_map = {
            hwnd: (title, proc_name, cls_name)
            for hwnd, title, proc_name, cls_name in found_windows
        }

        with self._lock:
            updated: List[DofusAccount] = []
            seen_hwnds: set[int] = set()

            # Conserver l'ordre personnalisé et l'état actif/muet des comptes déjà connus
            for acc in self._accounts:
                if acc.hwnd in found_map and acc.is_alive():
                    title, _, _ = found_map.pop(acc.hwnd)
                    acc.update_title(title)
                    updated.append(acc)
                    seen_hwnds.add(acc.hwnd)

            for hwnd, (title, proc_name, cls_name) in found_map.items():
                if hwnd not in seen_hwnds:
                    updated.append(
                        DofusAccount(
                            hwnd=hwnd,
                            title=title,
                            process_name=proc_name,
                            class_name=cls_name,
                            is_active=True,
                        )
                    )

            updated = updated[: self.MAX_ACCOUNTS]
            self._accounts = updated
            self._hwnd_map = {acc.hwnd: acc for acc in updated}
            return list(self._accounts)

    def get_account_by_hwnd(self, hwnd: int) -> Optional[DofusAccount]:
        """Retourne en O(1) thread-safe le compte correspondant au HWND s'il est actif et vivant."""
        if not hwnd:
            return None
        with self._lock:
            acc = self._hwnd_map.get(int(hwnd))
            is_active = bool(acc and acc.is_active)
        if acc is not None and is_active and acc.is_alive():
            return acc
        return None

    def get_targets(self, source_hwnd: int) -> List[DofusAccount]:
        """Retourne tous les comptes actifs et vivants autres que `source_hwnd`."""
        with self._lock:
            candidates = [
                acc for acc in self._accounts if acc.hwnd != source_hwnd and acc.is_active
            ]
        return [acc for acc in candidates if acc.is_alive()]

    def get_active_count(self) -> int:
        """Retourne le nombre de comptes actuellement actifs et vivants."""
        with self._lock:
            candidates = [acc for acc in self._accounts if acc.is_active]
        return sum(1 for acc in candidates if acc.is_alive())

    def has_active_accounts(self) -> bool:
        """Indique rapidement si au moins un compte Dofus actif est enregistré."""
        with self._lock:
            return any(acc.is_active for acc in self._accounts)

    def move_account(self, from_idx: int, to_idx: int) -> bool:
        """Réorganise atomiquement l'ordre d'un compte dans la liste."""
        with self._lock:
            n = len(self._accounts)
            if 0 <= from_idx < n and 0 <= to_idx < n and from_idx != to_idx:
                acc = self._accounts.pop(from_idx)
                self._accounts.insert(to_idx, acc)
                return True
            return False

    def toggle_account_active(self, index: int) -> Optional[bool]:
        """Bascule l'état actif/muet d'un compte de manière thread-safe."""
        with self._lock:
            if 0 <= index < len(self._accounts):
                acc = self._accounts[index]
                acc.is_active = not acc.is_active
                return acc.is_active
            return None
