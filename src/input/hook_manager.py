"""
Gestionnaire d'entrées Win32 natif et asynchrone pour Fusdo Manager (zéro pynput).

Architecture haute performance :
- Remplace le hook synchrone bloquant `WH_MOUSE_LL` par **Win32 Raw Input (`WM_INPUT`)** sur une fenêtre
  message-only (`HWND_MESSAGE`) : le noyau Windows ne bloque JAMAIS le curseur matériel ni DWM sur Python.
- **Zéro allocation par événement** : réutilise une unique structure `MSG` et `RAWINPUT` pré-allouée,
  appelle systématiquement `DefWindowProcW` pour libérer `HRAWINPUT` et ignore immédiatement les mouvements.
- **Désactivation réelle en pause** : appelle `RegisterRawInputDevices(RIDEV_REMOVE)` dès que le script
  est mis en pause (`is_enabled == False`), réduisant le flux de messages souris reçus par le processus à 0.
- **Raccourci global `F1..F12` modifiable à chaud** via `WM_APP_REBIND_HOTKEY` sur le thread propriétaire.
- **Thread `SequenceKeyWatcher` à 0 réveil au repos** (`Event.wait()` sans timeout périodique).
"""

import ctypes
from ctypes import wintypes
import threading
import time
from typing import Callable, Dict, List, Optional, Tuple

from ..core.click_engine import ClickEngine
from ..core.win32_api import (
    FUSDO_EXTRA_INFO,
    HWND_MESSAGE,
    RAWINPUT,
    RAWINPUTDEVICE,
    RAWINPUTHEADER,
    RI_KEY_BREAK,
    RI_MOUSE_LEFT_BUTTON_DOWN,
    RI_MOUSE_LEFT_BUTTON_UP,
    RID_INPUT,
    RIDEV_INPUTSINK,
    RIDEV_REMOVE,
    RIM_TYPEKEYBOARD,
    RIM_TYPEMOUSE,
    VK_CONTROL,
    VK_LBUTTON,
    VK_LCONTROL,
    VK_LMENU,
    VK_LSHIFT,
    VK_MENU,
    VK_RCONTROL,
    VK_RMENU,
    VK_RSHIFT,
    VK_SHIFT,
    VK_SPACE,
    VK_TAB,
    WM_APP,
    WM_HOTKEY,
    WM_INPUT,
    get_cursor_position,
    get_foreground_window,
    get_window_at_point,
    is_key_pressed,
    user32,
)
from ..core.window_manager import DofusAccount, WindowManager
from ..utils.config import VALID_COMBO_KEYS, normalize_combo_key, normalize_toggle_key
from ..utils.logger import get_logger

logger = get_logger("input_manager")

HOTKEY_TOGGLE_ID = 1

WM_APP_SYNC_RAW = WM_APP + 1
WM_APP_REBIND_HOTKEY = WM_APP + 2
WM_APP_STOP = WM_APP + 3

COMBO_KEY_VKS: Dict[str, int] = {
    "Ctrl": VK_CONTROL,
    "Alt": VK_MENU,
    "Shift": VK_SHIFT,
    "Tab": VK_TAB,
    "Espace": VK_SPACE,
}

_CANONICAL_COMBO_VK: Dict[int, int] = {
    VK_CONTROL: VK_CONTROL,
    VK_LCONTROL: VK_CONTROL,
    VK_RCONTROL: VK_CONTROL,
    VK_MENU: VK_MENU,
    VK_LMENU: VK_MENU,
    VK_RMENU: VK_MENU,
    VK_SHIFT: VK_SHIFT,
    VK_LSHIFT: VK_SHIFT,
    VK_RSHIFT: VK_SHIFT,
    VK_TAB: VK_TAB,
    VK_SPACE: VK_SPACE,
}

FUNCTION_KEY_VKS: Dict[str, int] = {f"F{i}": 0x6F + i for i in range(1, 13)}


def clamp_inter_click_delay(raw_dt: float, max_pause_s: float) -> float:
    """Conserve la pause réellement faite entre deux clics, plafonnée par le réglage « Pause max série »."""
    return max(0.030, min(max_pause_s, float(raw_dt)))


class InputManager:
    """Capture asynchrone des clics combo (Raw Input) et raccourci global On/Off (RegisterHotKey)."""

    MAX_SEQUENCE_CLICKS = 64

    def __init__(
        self,
        window_manager: WindowManager,
        click_engine: ClickEngine,
        on_toggle_callback: Optional[Callable[[bool], None]] = None,
        on_sequence_callback: Optional[Callable[[int, str], None]] = None,
        on_hotkey_status_callback: Optional[Callable[[str, bool], None]] = None,
        on_click_ignored_callback: Optional[Callable[[], None]] = None,
    ):
        self.wm = window_manager
        self.engine = click_engine
        self.on_toggle_callback = on_toggle_callback
        self.on_sequence_callback = on_sequence_callback
        self.on_hotkey_status_callback = on_hotkey_status_callback
        self.on_click_ignored_callback = on_click_ignored_callback
        self.sequence_max_pause_s: float = 2.0

        self._config_lock = threading.RLock()
        self.move_key_name: str = "Ctrl"
        self.move_key_vk: int = VK_CONTROL

        self.map_key_name: str = "Alt"
        self.map_key_vk: int = VK_MENU

        self.seq_key_name: str = "Tab"
        self.seq_key_vk: int = VK_TAB

        self.toggle_key_name: str = "F1"
        self.toggle_key_vk: int = FUNCTION_KEY_VKS["F1"]
        self.hotkey_registered: bool = False

        self._running: bool = False
        self._ready_event = threading.Event()
        self._hwnd_msg: int = 0
        self._raw_registered: bool = False
        self._pump_thread: Optional[threading.Thread] = None
        self._seq_watcher_thread: Optional[threading.Thread] = None

        self._state_lock = threading.Lock()
        # Suivi physique des touches combo via WM_INPUT clavier (insensible aux KEYUP synthétiques SendInput)
        self._phys_key_ts: Dict[Tuple[int, int], float] = {}
        self._pending_click: Optional[Tuple[int, float, float, str]] = None
        self._seq_clicks: List[Tuple[float, float, float]] = []
        self._seq_source_hwnd: int = 0
        self._seq_last_ts: float = 0.0
        self._seq_pending_down: bool = False
        self._seq_pending_release_ticks: int = 0
        self._seq_active_event = threading.Event()

    def start(self) -> None:
        """Démarre le thread unique de messages Win32 (Raw Input + HotKey) et le veilleur de séquence."""
        if self._running:
            return

        self._running = True
        self._ready_event.clear()

        self._pump_thread = threading.Thread(
            target=self._message_pump_loop,
            daemon=True,
            name="Win32InputPump",
        )
        self._pump_thread.start()
        self._ready_event.wait(timeout=2.0)

        self._seq_watcher_thread = threading.Thread(
            target=self._seq_watcher_loop,
            daemon=True,
            name="SequenceKeyWatcher",
        )
        self._seq_watcher_thread.start()

    def stop(self) -> None:
        """Arrête proprement tous les threads et libère la fenêtre message-only + hotkeys."""
        if not self._running:
            return

        self._running = False
        self._reset_sequence_recording()
        # Réveille immédiatement SequenceKeyWatcher (qui attend sans timeout)
        self._seq_active_event.set()

        hwnd = self._hwnd_msg
        if hwnd:
            user32.PostMessageW(hwnd, WM_APP_STOP, 0, 0)

        if self._pump_thread is not None and self._pump_thread.is_alive():
            if threading.current_thread() is not self._pump_thread:
                self._pump_thread.join(timeout=1.5)
        self._pump_thread = None

        if self._seq_watcher_thread is not None and self._seq_watcher_thread.is_alive():
            if threading.current_thread() is not self._seq_watcher_thread:
                self._seq_watcher_thread.join(timeout=1.5)
        self._seq_watcher_thread = None

    # --- Boucle Win32 Raw Input (Souris + Clavier) + RegisterHotKey (zéro allocation par message) ---
    def _set_raw_input_enabled(self, hwnd: int, enabled: bool) -> None:
        if not hwnd:
            return
        if enabled and not self._raw_registered:
            rids = (RAWINPUTDEVICE * 2)(
                RAWINPUTDEVICE(0x01, 0x02, RIDEV_INPUTSINK, hwnd),
                RAWINPUTDEVICE(0x01, 0x06, RIDEV_INPUTSINK, hwnd),
            )
            if user32.RegisterRawInputDevices(rids, 2, ctypes.sizeof(RAWINPUTDEVICE)):
                self._raw_registered = True
            else:
                logger.error("Échec RegisterRawInputDevices(RIDEV_INPUTSINK): err=%d", ctypes.get_last_error())
        elif not enabled and self._raw_registered:
            rids = (RAWINPUTDEVICE * 2)(
                RAWINPUTDEVICE(0x01, 0x02, RIDEV_REMOVE, None),
                RAWINPUTDEVICE(0x01, 0x06, RIDEV_REMOVE, None),
            )
            if user32.RegisterRawInputDevices(rids, 2, ctypes.sizeof(RAWINPUTDEVICE)):
                self._raw_registered = False
            else:
                logger.warning("Échec RegisterRawInputDevices(RIDEV_REMOVE): err=%d", ctypes.get_last_error())
            with self._state_lock:
                self._phys_key_ts.clear()

    def _bind_hotkey_on_pump_thread(self, hwnd: int, vk: int, key_name: str) -> None:
        if self.hotkey_registered:
            user32.UnregisterHotKey(hwnd, HOTKEY_TOGGLE_ID)
            self.hotkey_registered = False

        ok = bool(user32.RegisterHotKey(hwnd, HOTKEY_TOGGLE_ID, 0, vk))
        self.hotkey_registered = ok
        if not ok:
            logger.warning("Impossible d'enregistrer le raccourci global %s (err=%d)", key_name, ctypes.get_last_error())
        if self.on_hotkey_status_callback is not None:
            try:
                self.on_hotkey_status_callback(key_name, ok)
            except Exception:
                logger.exception("Erreur dans on_hotkey_status_callback")

    def _message_pump_loop(self) -> None:
        """Pompe Win32 native traitant WM_INPUT et WM_HOTKEY avec structures pré-allouées."""
        hwnd = int(
            user32.CreateWindowExW(
                0,
                "STATIC",
                "FusdoInputSink",
                0,
                0,
                0,
                0,
                0,
                HWND_MESSAGE,
                None,
                None,
                None,
            )
            or 0
        )
        self._hwnd_msg = hwnd
        if not hwnd:
            logger.error("CreateWindowExW(HWND_MESSAGE) a échoué (err=%d)", ctypes.get_last_error())
            self._ready_event.set()
            return

        with self._config_lock:
            initial_vk = self.toggle_key_vk
            initial_name = self.toggle_key_name

        self._bind_hotkey_on_pump_thread(hwnd, initial_vk, initial_name)
        self._set_raw_input_enabled(hwnd, bool(self.engine.is_enabled))
        self._ready_event.set()

        msg = wintypes.MSG()
        raw_buf = RAWINPUT()
        header_size = ctypes.sizeof(RAWINPUTHEADER)
        raw_struct_size = ctypes.sizeof(RAWINPUT)
        data_size = wintypes.UINT(raw_struct_size)
        invalid_uint = 0xFFFFFFFF

        try:
            while self._running:
                ret = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if ret <= 0:
                    break

                m = msg.message
                if m == WM_INPUT:
                    data_size.value = raw_struct_size
                    copied = user32.GetRawInputData(
                        msg.lParam,
                        RID_INPUT,
                        ctypes.byref(raw_buf),
                        ctypes.byref(data_size),
                        header_size,
                    )
                    # Obligatoire selon MSDN pour que Windows nettoie HRAWINPUT
                    if msg.hWnd:
                        user32.DefWindowProcW(msg.hWnd, m, msg.wParam, msg.lParam)

                    if copied == invalid_uint:
                        continue

                    rim_type = raw_buf.header.dwType
                    if rim_type == RIM_TYPEMOUSE:
                        # Filtrage par signature FUSDO_EXTRA_INFO (préserve les pavés tactiles PTP / RDP où hDevice == NULL)
                        if raw_buf.data.mouse.ulExtraInformation == FUSDO_EXTRA_INFO:
                            continue

                        btn_flags = raw_buf.data.mouse.usButtonFlags & (
                            RI_MOUSE_LEFT_BUTTON_DOWN | RI_MOUSE_LEFT_BUTTON_UP
                        )
                        if not btn_flags:
                            continue

                        cx, cy = get_cursor_position()
                        if btn_flags & RI_MOUSE_LEFT_BUTTON_DOWN:
                            self.handle_left_button(cx, cy, True)
                        if btn_flags & RI_MOUSE_LEFT_BUTTON_UP:
                            self.handle_left_button(cx, cy, False)

                    elif rim_type == RIM_TYPEKEYBOARD:
                        # Ignore nos propres KEYUP synthétiques (release_all_modifiers) pour garder l'état physique réel
                        if raw_buf.data.keyboard.ExtraInformation == FUSDO_EXTRA_INFO:
                            continue
                        canonical_vk = _CANONICAL_COMBO_VK.get(raw_buf.data.keyboard.VKey)
                        if canonical_vk is not None:
                            key_slot = (canonical_vk, raw_buf.data.keyboard.Flags & 0x06)
                            is_break = bool(raw_buf.data.keyboard.Flags & RI_KEY_BREAK)
                            with self._state_lock:
                                if is_break:
                                    self._phys_key_ts.pop(key_slot, None)
                                else:
                                    self._phys_key_ts[key_slot] = time.perf_counter()

                elif m == WM_HOTKEY and msg.wParam == HOTKEY_TOGGLE_ID:
                    self.toggle_script()

                elif m == WM_APP_SYNC_RAW:
                    self._set_raw_input_enabled(hwnd, bool(msg.wParam))

                elif m == WM_APP_REBIND_HOTKEY:
                    with self._config_lock:
                        vk = self.toggle_key_vk
                        name = self.toggle_key_name
                    self._bind_hotkey_on_pump_thread(hwnd, vk, name)

                elif m == WM_APP_STOP:
                    break
                else:
                    if msg.hWnd:
                        user32.DefWindowProcW(msg.hWnd, m, msg.wParam, msg.lParam)
        finally:
            self._set_raw_input_enabled(hwnd, False)
            if self.hotkey_registered:
                user32.UnregisterHotKey(hwnd, HOTKEY_TOGGLE_ID)
                self.hotkey_registered = False
            user32.DestroyWindow(hwnd)
            self._hwnd_msg = 0

    # --- Activation / Pause & Configuration des touches sans doublons ---
    def toggle_script(self) -> bool:
        """Bascule l'état global Actif/Pause et coupe/réactive Raw Input à la source."""
        new_state = not self.engine.is_enabled
        self.engine.is_enabled = new_state

        if not new_state:
            self._reset_sequence_recording()
            self._notify_sequence(0, "idle")

        hwnd = self._hwnd_msg
        if hwnd:
            if threading.current_thread() is self._pump_thread:
                self._set_raw_input_enabled(hwnd, new_state)
            else:
                user32.PostMessageW(hwnd, WM_APP_SYNC_RAW, int(new_state), 0)

        if self.on_toggle_callback is not None:
            try:
                self.on_toggle_callback(new_state)
            except Exception:
                logger.exception("Erreur dans on_toggle_callback")
        return new_state

    def assign_combo_key(self, role: str, key_name: str) -> Tuple[str, str, str]:
        """
        Assigne `key_name` au rôle ('move', 'map' ou 'seq').
        Si un autre rôle utilisait déjà cette touche, échange automatiquement leurs touches
        pour garantir qu'aucun doublon silencieux ne puisse exister.
        Retourne le triplet `(move_key_name, map_key_name, seq_key_name)`.
        """
        target_key = normalize_combo_key(key_name, "Ctrl")
        self._reset_sequence_recording()

        with self._config_lock:
            keys = {
                "move": self.move_key_name,
                "map": self.map_key_name,
                "seq": self.seq_key_name,
            }
            if role not in keys:
                return self.move_key_name, self.map_key_name, self.seq_key_name

            old_key = keys[role]
            if target_key != old_key:
                for other_role, other_val in keys.items():
                    if other_role != role and other_val == target_key:
                        if old_key not in {v for r, v in keys.items() if r not in (role, other_role)}:
                            keys[other_role] = old_key
                        else:
                            used = {target_key} | {
                                v for r, v in keys.items() if r not in (role, other_role)
                            }
                            keys[other_role] = next(k for k in VALID_COMBO_KEYS if k not in used)
                keys[role] = target_key

            self.move_key_name = keys["move"]
            self.move_key_vk = COMBO_KEY_VKS[self.move_key_name]

            self.map_key_name = keys["map"]
            self.map_key_vk = COMBO_KEY_VKS[self.map_key_name]

            self.seq_key_name = keys["seq"]
            self.seq_key_vk = COMBO_KEY_VKS[self.seq_key_name]

            return self.move_key_name, self.map_key_name, self.seq_key_name

    def set_move_key_by_name(self, key_name: str) -> None:
        self.assign_combo_key("move", key_name)

    def set_map_key_by_name(self, key_name: str) -> None:
        self.assign_combo_key("map", key_name)

    def set_seq_key_by_name(self, key_name: str) -> None:
        self.assign_combo_key("seq", key_name)

    def set_toggle_key_by_name(self, key_name: str) -> str:
        """Modifie la touche globale On/Off (F1..F12) et la ré-enregistre immédiatement à chaud."""
        canonical = normalize_toggle_key(key_name, self.toggle_key_name)
        with self._config_lock:
            self.toggle_key_name = canonical
            self.toggle_key_vk = FUNCTION_KEY_VKS[canonical]

        hwnd = self._hwnd_msg
        if hwnd and self._running:
            user32.PostMessageW(hwnd, WM_APP_REBIND_HOTKEY, 0, 0)
        return canonical

    def is_key_down(self, vk: int) -> bool:
        """
        Vérifie si la touche `vk` est physiquement maintenue.
        Combine `GetAsyncKeyState` et le suivi matériel `WM_INPUT` afin qu'un `SendInput(KEYUP)`
        lors d'un clic n'aveugle jamais les clics consécutifs tant que le doigt maintient la touche,
        avec auto-expiration de sécurité (1,2 s) si un bureau sécurisé UAC absorbe un KEY_BREAK.
        """
        if is_key_pressed(vk):
            return True
        now = time.perf_counter()
        with self._state_lock:
            stale = [
                slot
                for slot, ts in self._phys_key_ts.items()
                if slot[0] == vk and (now - ts) > 1.2
            ]
            for slot in stale:
                self._phys_key_ts.pop(slot, None)
            return any(slot[0] == vk for slot in self._phys_key_ts)

    # --- Enregistrement & Replay de séquence ---
    def _reset_sequence_recording(self) -> None:
        """Vide proprement l'état de clic et le tampon de séquence sous verrou."""
        with self._state_lock:
            self._pending_click = None
            self._seq_clicks.clear()
            self._seq_source_hwnd = 0
            self._seq_last_ts = 0.0
            self._seq_pending_down = False
            self._seq_pending_release_ticks = 0
            self._seq_active_event.clear()

    def _notify_sequence(self, count: int, state: str) -> None:
        if self.on_sequence_callback is not None:
            try:
                self.on_sequence_callback(count, state)
            except Exception:
                logger.exception("Erreur dans on_sequence_callback")

    def _notify_click_ignored(self) -> None:
        if self.on_click_ignored_callback is not None:
            try:
                self.on_click_ignored_callback()
            except Exception:
                logger.exception("Erreur dans on_click_ignored_callback")

    def _is_any_combo_key_down(self) -> bool:
        with self._config_lock:
            combo_vks = (self.map_key_vk, self.move_key_vk, self.seq_key_vk)
        return any(self.is_key_down(vk) for vk in combo_vks)

    def _flush_sequence_if_released(
        self,
    ) -> Optional[Tuple[int, Tuple[Tuple[float, float, float], ...]]]:
        """
        Extrait `(source_hwnd, série)` dès que la touche de séquence est relâchée.
        Retourne None si la touche est encore enfoncée ou si aucun clic complet n'est prêt.
        """
        with self._config_lock:
            seq_vk = self.seq_key_vk

        if self.is_key_down(seq_vk):
            return None

        # À lire AVANT de prendre `_state_lock` : `is_key_down()` prend ce même verrou non réentrant
        left_button_down = is_key_pressed(VK_LBUTTON)

        result: Optional[Tuple[int, Tuple[Tuple[float, float, float], ...]]] = None
        with self._state_lock:
            if self._seq_pending_down:
                if not left_button_down:
                    self._seq_pending_release_ticks += 1
                    if self._seq_pending_release_ticks >= 4:
                        self._seq_pending_down = False
                        self._seq_pending_release_ticks = 0

            if not self._seq_pending_down:
                if self._seq_clicks and self._seq_source_hwnd:
                    result = (self._seq_source_hwnd, tuple(self._seq_clicks))
                    self._seq_clicks.clear()
                self._pending_click = None
                self._seq_source_hwnd = 0
                self._seq_last_ts = 0.0
                self._seq_active_event.clear()
        return result

    def _seq_watcher_loop(self) -> None:
        """
        Thread strictement dormant (0 réveil au repos : `wait()` sans timeout)
        réveillé uniquement pendant l'enregistrement d'une série de clics.
        """
        while self._running:
            self._seq_active_event.wait()
            if not self._running:
                break

            while self._running and self._seq_active_event.is_set():
                if not self.engine.is_enabled:
                    self._reset_sequence_recording()
                    self._notify_sequence(0, "idle")
                    break

                flushed = self._flush_sequence_if_released()
                if flushed is not None:
                    source_hwnd, sequence_to_run = flushed
                    self._notify_sequence(len(sequence_to_run), "replaying")
                    if not self.engine.enqueue_sequence(source_hwnd, sequence_to_run):
                        self._notify_sequence(0, "idle")
                    break

                if not self._seq_active_event.is_set():
                    break

                time.sleep(0.010)

    def _resolve_source_window(self, x: int, y: int) -> Optional[DofusAccount]:
        """Identifie en priorité la fenêtre Dofus située sous le curseur, sinon la fenêtre active."""
        pt_hwnd = get_window_at_point(x, y)
        source = self.wm.get_account_by_hwnd(pt_hwnd)
        if source is None:
            source = self.wm.get_account_by_hwnd(get_foreground_window())
        return source

    def handle_left_button(self, x: int, y: int, pressed: bool) -> None:
        """
        Traite un événement physique du bouton gauche de la souris :
        - Touche Map + Clic -> 'map_change'
        - Touche Déplacement + Clic -> 'move'
        - Touche Série + Clic -> 'sequence' (enregistrement puis replay au relâchement)
        """
        if not self.engine.is_enabled or self.engine.is_replicating:
            with self._state_lock:
                self._pending_click = None
                self._seq_pending_down = False
            if pressed and self.engine.is_enabled and self._is_any_combo_key_down():
                self._notify_click_ignored()
            return

        if pressed:
            with self._config_lock:
                map_vk = self.map_key_vk
                move_vk = self.move_key_vk
                seq_vk = self.seq_key_vk

            if self.is_key_down(map_vk):
                action_mode = "map_change"
            elif self.is_key_down(move_vk):
                action_mode = "move"
            elif self.is_key_down(seq_vk):
                action_mode = "sequence"
            else:
                with self._state_lock:
                    self._pending_click = None
                return

            source = self._resolve_source_window(int(x), int(y))
            if source is None:
                return

            source_rect = source.get_rect()
            if not source_rect or source_rect["width"] <= 0 or source_rect["height"] <= 0:
                return

            if not (
                source_rect["x"] <= x < source_rect["x"] + source_rect["width"]
                and source_rect["y"] <= y < source_rect["y"] + source_rect["height"]
            ):
                return

            if action_mode == "sequence":
                norm_x = max(0.0, min(1.0, (x - source_rect["x"]) / float(source_rect["width"])))
                norm_y = max(0.0, min(1.0, (y - source_rect["y"]) / float(source_rect["height"])))
                with self._state_lock:
                    # Empêche de mélanger deux fenêtres sources distinctes au sein d'une même série
                    if self._seq_source_hwnd and self._seq_source_hwnd != source.hwnd:
                        self._pending_click = None
                        return
                    self._pending_click = (source.hwnd, norm_x, norm_y, "sequence")
                    if not self._seq_clicks and self._seq_source_hwnd == 0:
                        self._seq_source_hwnd = source.hwnd
                    self._seq_pending_down = True
                    self._seq_pending_release_ticks = 0
                    self._seq_active_event.set()
            else:
                with self._state_lock:
                    self._pending_click = (source.hwnd, float(x), float(y), action_mode)
        else:
            notify_count: Optional[int] = None
            click_to_enqueue: Optional[Tuple[int, int, int, str]] = None

            with self._state_lock:
                if self._pending_click is None:
                    self._seq_pending_down = False
                    return

                source_hwnd, px, py, action_mode = self._pending_click
                self._pending_click = None

                if action_mode == "sequence":
                    now = time.perf_counter()
                    self._seq_pending_down = False
                    self._seq_pending_release_ticks = 0
                    if len(self._seq_clicks) < self.MAX_SEQUENCE_CLICKS:
                        if not self._seq_clicks:
                            self._seq_source_hwnd = source_hwnd
                        delay_s = (
                            0.0
                            if not self._seq_clicks
                            else clamp_inter_click_delay(now - self._seq_last_ts, self.sequence_max_pause_s)
                        )
                        self._seq_clicks.append((px, py, delay_s))
                        self._seq_last_ts = now
                    notify_count = len(self._seq_clicks)
                else:
                    click_to_enqueue = (source_hwnd, int(px), int(py), action_mode)

            if notify_count is not None:
                self._notify_sequence(notify_count, "recording")
            elif click_to_enqueue is not None:
                shwnd, cx, cy, mode = click_to_enqueue
                if not self.engine.enqueue_click(shwnd, cx, cy, mode) and self.engine.is_enabled:
                    self._notify_click_ignored()
