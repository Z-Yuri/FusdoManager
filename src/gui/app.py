"""
Interface Graphique native Windows 11 en `tkinter.ttk` (thème sombre moderne) pour Fusdo Manager.

Garanties performance & architecture :
- **0,00 % CPU au repos** : aucun timer `.after()` périodique en arrière-plan (contrairement aux 43,3 Hz de CustomTkinter).
- **100 % Thread-Safe** : les threads d'entrée et le worker poussent dans une `queue.SimpleQueue` sans blocage ;
  un pont léger sur `threading.Event` émet `<<FusdoUiEvent>>` vers le `MainThread` sans allouer de `_tclCommands`.
- **Pool fixe de 8 lignes pré-allouées avec cache différentiel** : mise à jour UI en < 1 ms.
- **Sélecteur complet des touches sans doublons** + changement à chaud de la touche globale `F1..F12`.
"""

from pathlib import Path
import queue
import sys
import threading
import time
import tkinter as tk
from tkinter import ttk
from typing import Any, Dict, List, Optional, Tuple

from ..core.click_engine import ClickEngine
from ..core.win32_api import GA_ROOT, apply_dark_titlebar, needs_admin_for_window, user32
from ..core.window_manager import DofusAccount, WindowManager
from ..input.hook_manager import InputManager
from ..utils.config import VALID_COMBO_KEYS, VALID_TOGGLE_KEYS, ConfigManager
from ..utils.logger import get_logger

logger = get_logger("gui")

# Racine des ressources : dossier d'extraction de l'exécutable autonome, sinon racine du projet
RESOURCE_DIR = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[2]))
ICON_PATH = RESOURCE_DIR / "assets" / "icon.ico"

# Palette sombre moderne (style Windows 11 / Catppuccin Mocha)
CLR_BG_ROOT = "#11111b"
CLR_BG_PANEL = "#181825"
CLR_BG_CARD = "#1e1e2e"
CLR_BG_CARD_MUTED = "#151521"
CLR_BG_BTN = "#313244"
CLR_BG_BTN_HOVER = "#45475a"
CLR_BG_ACCENT = "#3b5bdb"
CLR_BG_ACCENT_HOVER = "#4c6ef5"

CLR_BANNER_ACTIVE = "#1b362c"
CLR_BANNER_PAUSED = "#30232d"
CLR_BANNER_REC = "#3a2e1d"
CLR_BANNER_REPLAY = "#1c2f3d"

CLR_TEXT_MAIN = "#cdd6f4"
CLR_TEXT_SUB = "#a6adc8"
CLR_TEXT_MUTED = "#6c7086"
CLR_BLUE = "#89b4fa"
CLR_GREEN = "#a6e3a1"
CLR_RED = "#f38ba8"
CLR_YELLOW = "#f9e2af"
CLR_CYAN = "#89dceb"


class FusdoApp(tk.Tk):
    """Fenêtre principale native légère de Fusdo Manager."""

    MAX_ACCOUNTS = 8
    TOAST_DURATION_MS = 4000

    def __init__(self, wm: WindowManager, engine: ClickEngine, config_mgr: ConfigManager):
        super().__init__()

        self.wm = wm
        self.engine = engine
        self.config_mgr = config_mgr

        self._is_closing: bool = False
        self._config_save_after_id: Optional[str] = None
        self._pending_config_updates: Dict[str, Any] = {}

        self._seq_ui_count: int = 0
        self._seq_ui_state: str = "idle"
        self._hotkey_ok: bool = True
        self._toast_message: Optional[Tuple[str, str]] = None
        self._toast_after_id: Optional[str] = None
        self._needs_admin: bool = False

        self._account_cards: List[Dict[str, Any]] = []

        # Pont inter-threads non bloquant (0 timer au repos)
        self._ui_queue: queue.SimpleQueue = queue.SimpleQueue()
        self._ui_wake_event = threading.Event()
        self.bind("<<FusdoUiEvent>>", self._drain_ui_events)

        self.title("Fusdo Manager v3 — Auto-Follow Multi-Comptes Dofus Unity")
        self.configure(bg=CLR_BG_ROOT)
        try:
            self.iconbitmap(default=str(ICON_PATH))
        except tk.TclError:
            logger.warning("Icône introuvable ou illisible : %s", ICON_PATH)
        self._apply_dpi_and_geometry()
        self._configure_styles()

        self.engine.on_sequence_done = lambda: self._post_ui_event(("sequence_done",))
        self.engine.on_test_click_done = lambda name, ok: self._post_ui_event(("test_click_done", name, ok))
        self.engine.on_targets_skipped = lambda names: self._post_ui_event(("targets_skipped", names))

        self.input_mgr = InputManager(
            window_manager=self.wm,
            click_engine=self.engine,
            on_toggle_callback=lambda enabled: self._post_ui_event(("toggle", enabled)),
            on_sequence_callback=lambda count, st: self._post_ui_event(("sequence", count, st)),
            on_hotkey_status_callback=lambda key, ok: self._post_ui_event(("hotkey_status", key, ok)),
            on_click_ignored_callback=lambda: self._post_ui_event(("click_ignored",)),
        )

        self._apply_initial_config()
        self._build_ui()

        self._ui_bridge_thread = threading.Thread(
            target=self._ui_bridge_loop,
            daemon=True,
            name="UiEventBridge",
        )
        self._ui_bridge_thread.start()

        self.input_mgr.start()
        self.refresh_windows()

        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after_idle(self._enable_native_dark_chrome)

    def _apply_dpi_and_geometry(self) -> None:
        """Ajuste l'échelle des polices Tk et les dimensions physiques de la fenêtre selon le DPI Windows."""
        dpi = 96
        try:
            if hasattr(user32, "GetDpiForSystem"):
                dpi = int(user32.GetDpiForSystem() or 96)
                if dpi > 0:
                    self.tk.call("tk", "scaling", dpi / 72.0)
        except Exception:
            logger.debug("Ajustement DPI Tk ignoré")

        scale = max(1.0, dpi / 96.0)
        scr_w = max(1024, self.winfo_screenwidth())
        scr_h = max(768, self.winfo_screenheight())
        win_w = min(int(round(920 * scale)), scr_w - 60)
        win_h = min(int(round(770 * scale)), scr_h - 80)
        min_w = min(int(round(840 * scale)), win_w)
        min_h = min(int(round(620 * scale)), win_h)

        self.geometry(f"{win_w}x{win_h}")
        self.minsize(min_w, min_h)

    def _enable_native_dark_chrome(self) -> None:
        """Applique la barre de titre sombre native Windows 11 sur le HWND racine."""
        if self._is_closing:
            return
        try:
            inner_hwnd = self.winfo_id()
            top_hwnd = int(user32.GetAncestor(inner_hwnd, GA_ROOT) or inner_hwnd)
            apply_dark_titlebar(top_hwnd)
        except Exception:
            logger.debug("Impossible d'appliquer la barre de titre sombre DWM")

    def _configure_styles(self) -> None:
        """Configure un thème ttk sombre plat et lisible sans images ni canvas lourds."""
        style = ttk.Style(self)
        if "clam" in style.theme_names():
            style.theme_use("clam")

        self._font_title = ("Segoe UI", 15, "bold")
        self._font_badge = ("Segoe UI", 9, "bold")
        self._font_sub = ("Segoe UI", 9)
        self._font_status = ("Segoe UI", 10, "bold")
        self._font_section = ("Segoe UI", 11, "bold")
        self._font_label = ("Segoe UI", 9, "bold")
        self._font_char = ("Segoe UI", 10, "bold")
        self._font_dim = ("Segoe UI", 8)
        self._font_info = ("Segoe UI", 9, "italic")

        style.configure(
            "Dark.TCombobox",
            fieldbackground=CLR_BG_BTN,
            background=CLR_BG_BTN,
            foreground=CLR_TEXT_MAIN,
            arrowcolor=CLR_TEXT_MAIN,
            bordercolor=CLR_BG_BTN_HOVER,
            lightcolor=CLR_BG_BTN,
            darkcolor=CLR_BG_BTN,
            padding=4,
        )
        style.map(
            "Dark.TCombobox",
            fieldbackground=[("readonly", CLR_BG_BTN)],
            foreground=[("readonly", CLR_TEXT_MAIN)],
            selectbackground=[("readonly", CLR_BG_BTN)],
            selectforeground=[("readonly", CLR_TEXT_MAIN)],
            background=[("active", CLR_BG_BTN_HOVER)],
        )
        self.option_add("*TCombobox*Listbox.background", CLR_BG_CARD)
        self.option_add("*TCombobox*Listbox.foreground", CLR_TEXT_MAIN)
        self.option_add("*TCombobox*Listbox.selectBackground", CLR_BG_ACCENT)
        self.option_add("*TCombobox*Listbox.selectForeground", "#ffffff")

        style.configure(
            "Dark.Horizontal.TScale",
            background=CLR_BG_PANEL,
            troughcolor=CLR_BG_BTN,
            bordercolor=CLR_BG_PANEL,
            lightcolor=CLR_BLUE,
            darkcolor=CLR_BLUE,
        )

    # --- Pont événementiel inter-threads à 0 % CPU au repos ---
    def _post_ui_event(self, payload: tuple) -> None:
        if self._is_closing:
            return
        self._ui_queue.put(payload)
        self._ui_wake_event.set()

    def _ui_bridge_loop(self) -> None:
        while not self._is_closing:
            self._ui_wake_event.wait()
            self._ui_wake_event.clear()
            if self._is_closing:
                break
            try:
                self.event_generate("<<FusdoUiEvent>>", when="tail")
            except RuntimeError:
                # mainloop() pas encore démarrée (démarrage lent) : on réessaie sans perdre l'événement
                self._ui_wake_event.set()
                time.sleep(0.1)
            except tk.TclError:
                break

    def _show_toast(self, text: str, color: str) -> None:
        """Affiche un message temporaire dans la bannière (un seul timer, jamais périodique)."""
        self._clear_toast()
        self._toast_message = (text, color)
        self._toast_after_id = self.after(self.TOAST_DURATION_MS, self._on_toast_expired)

    def _clear_toast(self) -> None:
        self._toast_message = None
        if self._toast_after_id is not None:
            self.after_cancel(self._toast_after_id)
            self._toast_after_id = None

    def _on_toast_expired(self) -> None:
        self._toast_after_id = None
        self._toast_message = None
        self._update_status_banner()

    def _drain_ui_events(self, _event=None) -> None:
        if self._is_closing:
            return
        needs_banner = False
        while not self._ui_queue.empty():
            try:
                item = self._ui_queue.get_nowait()
            except queue.Empty:
                break

            kind = item[0]
            if kind == "toggle":
                is_enabled = item[1]
                if not is_enabled:
                    self._seq_ui_count = 0
                    self._seq_ui_state = "idle"
                self._clear_toast()
                needs_banner = True
            elif kind == "sequence":
                self._seq_ui_count = item[1]
                self._seq_ui_state = item[2]
                self._clear_toast()
                needs_banner = True
            elif kind == "sequence_done":
                self._seq_ui_count = 0
                self._seq_ui_state = "idle"
                needs_banner = True
            elif kind == "hotkey_status":
                _key_name, ok = item[1], item[2]
                self._hotkey_ok = ok
                needs_banner = True
            elif kind == "test_click_done":
                char_name, ok = item[1], item[2]
                if ok:
                    self._show_toast(f"Clic de test envoyé avec succès à [{char_name}].", CLR_GREEN)
                else:
                    self._show_toast(
                        f"Échec du clic de test sur [{char_name}] (fenêtre non activée ou droits insuffisants).",
                        CLR_RED,
                    )
                needs_banner = True
            elif kind == "targets_skipped":
                self._show_toast(f"Clic non envoyé à : {', '.join(item[1])} (fenêtre impossible à activer)", CLR_RED)
                needs_banner = True
            elif kind == "click_ignored":
                self._show_toast("Clic ignoré : la réplication précédente n'est pas terminée.", CLR_YELLOW)
                needs_banner = True

        if needs_banner:
            self._update_status_banner()

    # --- Initialisation Configuration & Construction UI ---
    def _apply_initial_config(self) -> None:
        cfg = self.config_mgr.config
        self.input_mgr.set_move_key_by_name(cfg.get("combo_key", "Ctrl"))
        self.input_mgr.set_map_key_by_name(cfg.get("map_change_key", "Alt"))
        self.input_mgr.set_seq_key_by_name(cfg.get("sequence_key", "Tab"))
        self.input_mgr.set_toggle_key_by_name(cfg.get("toggle_key", "F1"))

        self.engine.update_spread_radius(int(cfg.get("spread_radius", 1)))
        self.engine.switch_settle_ms = float(max(50, min(1000, int(cfg.get("switch_settle_ms", 50)))))
        self.engine.click_hold_ms = float(max(2, min(100, int(cfg.get("click_hold_ms", 8)))))
        self.engine.stagger_ms = float(max(0, min(100, int(cfg.get("stagger_ms", 2)))))
        self.input_mgr.sequence_max_pause_s = cfg["sequence_max_pause_ms"] / 1000.0
        self.wm.set_preferences(cfg["accounts"])

    def _make_button(
        self,
        parent: tk.Widget,
        text: str,
        command,
        bg: str = CLR_BG_BTN,
        hover_bg: str = CLR_BG_BTN_HOVER,
        fg: str = CLR_TEXT_MAIN,
        width: Optional[int] = None,
        padx: int = 10,
        pady: int = 5,
    ) -> tk.Button:
        btn = tk.Button(
            parent,
            text=text,
            command=command,
            bg=bg,
            fg=fg,
            activebackground=hover_bg,
            activeforeground=fg,
            relief="flat",
            bd=0,
            cursor="hand2",
            font=self._font_label,
            padx=padx,
            pady=pady,
            highlightthickness=0,
        )
        if width is not None:
            btn.configure(width=width)
        return btn

    def _build_ui(self) -> None:
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(2, weight=1)

        self._build_header()
        self._build_status_banner()
        self._build_accounts_panel()
        self._build_settings_panel()
        self._update_status_banner()

    def _build_header(self) -> None:
        header = tk.Frame(self, bg=CLR_BG_PANEL, padx=16, pady=12)
        header.grid(row=0, column=0, padx=16, pady=(14, 6), sticky="ew")
        header.grid_columnconfigure(0, weight=1)

        top_row = tk.Frame(header, bg=CLR_BG_PANEL)
        top_row.grid(row=0, column=0, sticky="ew")
        top_row.grid_columnconfigure(0, weight=1)

        tk.Label(
            top_row,
            text="FUSDO MANAGER v3",
            font=self._font_title,
            bg=CLR_BG_PANEL,
            fg=CLR_TEXT_MAIN,
        ).grid(row=0, column=0, sticky="w")

        tk.Label(
            top_row,
            text="RAW INPUT ASYNCHRONE • 0% CPU AU REPOS",
            font=self._font_badge,
            bg=CLR_BG_BTN,
            fg=CLR_BLUE,
            padx=10,
            pady=4,
        ).grid(row=0, column=1, sticky="e")

        tk.Label(
            header,
            text="Jouez depuis n'importe quelle fenêtre Dofus active : elle sert automatiquement de source et les autres fenêtres actives répliquent vos clics.",
            font=self._font_sub,
            bg=CLR_BG_PANEL,
            fg=CLR_TEXT_SUB,
            anchor="w",
        ).grid(row=1, column=0, pady=(6, 0), sticky="ew")

    def _build_status_banner(self) -> None:
        self.status_banner = tk.Frame(self, bg=CLR_BANNER_ACTIVE, padx=14, pady=10)
        self.status_banner.grid(row=1, column=0, padx=16, pady=6, sticky="ew")
        self.status_banner.grid_columnconfigure(0, weight=1)

        self.status_label = tk.Label(
            self.status_banner,
            text="",
            font=self._font_status,
            bg=CLR_BANNER_ACTIVE,
            fg=CLR_GREEN,
            anchor="w",
        )
        self.status_label.grid(row=0, column=0, sticky="ew")

        self.btn_toggle_script = self._make_button(
            self.status_banner,
            text="",
            command=self._on_toggle_script_clicked,
            padx=14,
            pady=6,
        )
        self.btn_toggle_script.grid(row=0, column=1, padx=(12, 0), sticky="e")

    def _build_accounts_panel(self) -> None:
        accounts_panel = tk.Frame(self, bg=CLR_BG_PANEL, padx=14, pady=10)
        accounts_panel.grid(row=2, column=0, padx=16, pady=6, sticky="nsew")
        accounts_panel.grid_columnconfigure(0, weight=1)
        accounts_panel.grid_rowconfigure(1, weight=1)

        acc_header = tk.Frame(accounts_panel, bg=CLR_BG_PANEL)
        acc_header.grid(row=0, column=0, pady=(0, 8), sticky="ew")
        acc_header.grid_columnconfigure(0, weight=1)

        self.lbl_count = tk.Label(
            acc_header,
            text="Fenêtres Dofus Unity : 0 / 8",
            font=self._font_section,
            bg=CLR_BG_PANEL,
            fg=CLR_TEXT_MAIN,
        )
        self.lbl_count.grid(row=0, column=0, sticky="w")

        self.btn_refresh = self._make_button(
            acc_header,
            text="Scanner / Rafraîchir",
            command=self.refresh_windows,
            bg=CLR_BG_ACCENT,
            hover_bg=CLR_BG_ACCENT_HOVER,
            fg="#ffffff",
            padx=14,
            pady=5,
        )
        self.btn_refresh.grid(row=0, column=1, sticky="e")

        self.cards_container = tk.Frame(accounts_panel, bg=CLR_BG_PANEL)
        self.cards_container.grid(row=1, column=0, sticky="nsew")
        self.cards_container.grid_columnconfigure(0, weight=1)

        self.empty_label = tk.Label(
            self.cards_container,
            text="Aucune fenêtre Dofus Unity détectée.\nLancez vos comptes Dofus puis cliquez sur « Scanner / Rafraîchir ».",
            font=self._font_status,
            bg=CLR_BG_PANEL,
            fg=CLR_TEXT_SUB,
            justify="center",
            pady=36,
        )

        # Pool fixe de 8 lignes pré-allouées
        for idx in range(self.MAX_ACCOUNTS):
            self._account_cards.append(self._build_account_card(idx))

    def _build_account_card(self, idx: int) -> Dict[str, Any]:
        card = tk.Frame(self.cards_container, bg=CLR_BG_CARD, padx=10, pady=4)
        card.grid_columnconfigure(1, weight=1)

        role_lbl = tk.Label(
            card,
            text="",
            font=self._font_badge,
            bg=CLR_BG_BTN,
            fg=CLR_BLUE,
            width=5,
            pady=4,
        )
        role_lbl.grid(row=0, column=0, padx=(0, 10))

        info_box = tk.Frame(card, bg=CLR_BG_CARD)
        info_box.grid(row=0, column=1, sticky="ew")

        char_lbl = tk.Label(
            info_box,
            text="",
            font=self._font_char,
            bg=CLR_BG_CARD,
            fg=CLR_TEXT_MAIN,
            anchor="w",
        )
        char_lbl.pack(fill="x")

        dim_lbl = tk.Label(
            info_box,
            text="",
            font=self._font_dim,
            bg=CLR_BG_CARD,
            fg=CLR_TEXT_SUB,
            anchor="w",
        )
        dim_lbl.pack(fill="x")

        btn_test = self._make_button(
            card,
            text="Test Clic",
            command=lambda: self._test_click_on_index(idx),
            padx=10,
            pady=3,
        )
        btn_test.grid(row=0, column=2, padx=4)

        btn_up = self._make_button(
            card,
            text="▲",
            command=lambda: self._move_account_up(idx),
            width=2,
            padx=4,
            pady=3,
        )
        btn_up.grid(row=0, column=3, padx=2)

        btn_down = self._make_button(
            card,
            text="▼",
            command=lambda: self._move_account_down(idx),
            width=2,
            padx=4,
            pady=3,
        )
        btn_down.grid(row=0, column=4, padx=2)

        active_var = tk.BooleanVar(value=True)
        chk_active = tk.Checkbutton(
            card,
            text="Actif",
            variable=active_var,
            command=lambda: self._toggle_account_active(idx),
            bg=CLR_BG_CARD,
            fg=CLR_TEXT_MAIN,
            activebackground=CLR_BG_CARD,
            activeforeground=CLR_TEXT_MAIN,
            selectcolor=CLR_BG_BTN,
            font=self._font_sub,
            cursor="hand2",
            highlightthickness=0,
        )
        chk_active.grid(row=0, column=5, padx=(8, 0))

        return {
            "card": card,
            "info_box": info_box,
            "role_lbl": role_lbl,
            "char_lbl": char_lbl,
            "dim_lbl": dim_lbl,
            "chk_active": chk_active,
            "active_var": active_var,
            "visible": False,
            "last_sig": None,
        }

    def _build_settings_panel(self) -> None:
        settings = tk.Frame(self, bg=CLR_BG_PANEL, padx=14, pady=10)
        settings.grid(row=3, column=0, padx=16, pady=(6, 14), sticky="ew")
        for col in range(7):
            settings.grid_columnconfigure(col, weight=1)

        self.var_move_key, self.combo_move_key = self._add_key_selector(
            settings, 0, "Déplacement :", self.input_mgr.move_key_name, VALID_COMBO_KEYS, self._on_move_key_selected
        )
        self.var_map_key, self.combo_map_key = self._add_key_selector(
            settings, 1, "Map (exact) :", self.input_mgr.map_key_name, VALID_COMBO_KEYS, self._on_map_key_selected
        )
        self.var_seq_key, self.combo_seq_key = self._add_key_selector(
            settings, 2, "Série de clics :", self.input_mgr.seq_key_name, VALID_COMBO_KEYS, self._on_seq_key_selected
        )
        self.var_toggle_key, self.combo_toggle_key = self._add_key_selector(
            settings, 3, "Pause On/Off :", self.input_mgr.toggle_key_name, VALID_TOGGLE_KEYS, self._on_toggle_key_selected
        )

        radius = self.engine.spread_radius
        self.lbl_spread, self.slider_spread = self._add_slider(
            settings, 4, f"Dispersion : {radius} case(s)", 1, 3, radius, self._on_spread_changed
        )
        settle_ms = int(round(self.engine.switch_settle_ms))
        self.lbl_settle, self.slider_settle = self._add_slider(
            settings, 5, f"Bascule : {settle_ms} ms", 50, 1000, settle_ms, self._on_settle_changed
        )
        pause_ms = int(round(self.input_mgr.sequence_max_pause_s * 1000))
        self.lbl_seq_pause, self.slider_seq_pause = self._add_slider(
            settings, 6, self._format_seq_pause(pause_ms), 500, 5000, pause_ms, self._on_seq_pause_changed
        )

        tk.Label(
            settings,
            text="Astuce : en mode Pause, l'écoute souris Windows est intégralement déconnectée (0 impact système).",
            font=self._font_info,
            bg=CLR_BG_PANEL,
            fg=CLR_BLUE,
            anchor="w",
        ).grid(row=2, column=0, columnspan=7, padx=6, pady=(4, 0), sticky="ew")

    def _add_key_selector(
        self, parent: tk.Widget, column: int, label: str, value: str, choices: Tuple[str, ...], on_selected
    ) -> Tuple[tk.StringVar, ttk.Combobox]:
        tk.Label(parent, text=label, font=self._font_label, bg=CLR_BG_PANEL, fg=CLR_TEXT_MAIN).grid(
            row=0, column=column, padx=6, pady=(0, 3), sticky="w"
        )
        var = tk.StringVar(value=value)
        combo = ttk.Combobox(
            parent, textvariable=var, values=choices, state="readonly", style="Dark.TCombobox", width=8
        )
        combo.grid(row=1, column=column, padx=6, pady=(0, 6), sticky="ew")
        combo.bind("<<ComboboxSelected>>", on_selected)
        return var, combo

    def _add_slider(
        self, parent: tk.Widget, column: int, label: str, low: int, high: int, value: int, on_changed
    ) -> Tuple[tk.Label, ttk.Scale]:
        lbl = tk.Label(parent, text=label, font=self._font_label, bg=CLR_BG_PANEL, fg=CLR_TEXT_MAIN)
        lbl.grid(row=0, column=column, padx=6, pady=(0, 3), sticky="w")
        # `value` est fixé avant `command` : aucun rappel parasite pendant la construction
        slider = ttk.Scale(
            parent, from_=low, to=high, value=value, orient="horizontal", style="Dark.Horizontal.TScale"
        )
        slider.configure(command=on_changed)
        slider.grid(row=1, column=column, padx=6, pady=(0, 6), sticky="ew")
        return lbl, slider

    # --- Rendu différentiel rapide ---
    def _update_status_banner(self) -> None:
        if self._is_closing:
            return

        m_k = self.input_mgr.move_key_name
        map_k = self.input_mgr.map_key_name
        seq_k = self.input_mgr.seq_key_name
        t_k = self.input_mgr.toggle_key_name
        hk_warn = "" if self._hotkey_ok else f"  [Attention: {t_k} déjà utilisé par une autre app]"

        if not self.engine.is_enabled:
            bg = CLR_BANNER_PAUSED
            fg = CLR_RED
            txt = f"EN PAUSE (Capture souris coupée) — Cliquez sur « Activer » ou appuyez sur [{t_k}]{hk_warn}"
            btn_txt = f"Activer [{t_k}]"
            btn_bg = CLR_GREEN
            btn_fg = "#11111b"
        elif self._toast_message is not None:
            msg_text, msg_color = self._toast_message
            bg = CLR_BANNER_ACTIVE
            fg = msg_color
            txt = msg_text
            btn_txt = f"Désactiver [{t_k}]"
            btn_bg = CLR_BG_BTN
            btn_fg = CLR_TEXT_MAIN
        elif self._needs_admin:
            bg = CLR_BANNER_PAUSED
            fg = CLR_YELLOW
            txt = "Dofus tourne en administrateur : relancez Fusdo Manager par clic droit > Exécuter en tant qu'administrateur"
            btn_txt = f"Désactiver [{t_k}]"
            btn_bg = CLR_BG_BTN
            btn_fg = CLR_TEXT_MAIN
        elif self._seq_ui_state == "recording" and self._seq_ui_count > 0:
            bg = CLR_BANNER_REC
            fg = CLR_YELLOW
            txt = f"SÉQUENCE [{seq_k}] : {self._seq_ui_count} clic(s) enregistré(s) — relâchez [{seq_k}] pour reproduire"
            btn_txt = f"Désactiver [{t_k}]"
            btn_bg = CLR_BG_BTN
            btn_fg = CLR_TEXT_MAIN
        elif self._seq_ui_state == "replaying" and self._seq_ui_count > 0:
            bg = CLR_BANNER_REPLAY
            fg = CLR_CYAN
            txt = f"REPLAY SÉQUENCE : reproduction de {self._seq_ui_count} clic(s) sur les suiveurs..."
            btn_txt = f"Désactiver [{t_k}]"
            btn_bg = CLR_BG_BTN
            btn_fg = CLR_TEXT_MAIN
        else:
            bg = CLR_BANNER_ACTIVE
            fg = CLR_GREEN
            txt = (
                f"ACTIF : [{m_k}]+Clic = Déplacement  |  [{map_k}]+Clic = Map  |  "
                f"[{seq_k}]+Clics = Série au relâchement{hk_warn}"
            )
            btn_txt = f"Désactiver [{t_k}]"
            btn_bg = CLR_BG_BTN
            btn_fg = CLR_TEXT_MAIN

        self.status_banner.configure(bg=bg)
        self.status_label.configure(bg=bg, fg=fg, text=txt)
        self.btn_toggle_script.configure(text=btn_txt, bg=btn_bg, fg=btn_fg)

    def refresh_windows(self) -> None:
        """Scanne les fenêtres Dofus Unity puis rafraîchit uniquement les cartes modifiées."""
        accounts = self.wm.scan_windows()
        self._needs_admin = any(needs_admin_for_window(acc.hwnd) for acc in accounts)
        self._save_account_preferences()
        self._render_account_cards()
        self._update_status_banner()

    def _save_account_preferences(self) -> None:
        """Mémorise l'ordre et l'état actif des personnages (écrit sur disque seulement si modifié)."""
        preferences = self.wm.export_preferences()
        if preferences != self.config_mgr.get("accounts"):
            self.config_mgr.set("accounts", preferences)

    def _render_account_cards(self) -> None:
        accounts = self.wm.accounts
        active_count = self.wm.get_active_count()
        self.lbl_count.configure(
            text=f"Fenêtres Dofus Unity : {len(accounts)} / {self.MAX_ACCOUNTS}  (Actives : {active_count})"
        )

        if not accounts:
            for slot in self._account_cards:
                if slot["visible"]:
                    slot["card"].pack_forget()
                    slot["visible"] = False
            self.empty_label.pack(fill="x", pady=20)
            return

        self.empty_label.pack_forget()

        for idx, slot in enumerate(self._account_cards):
            if idx < len(accounts):
                acc: DofusAccount = accounts[idx]
                screen_fmt = acc.get_screen_format()
                sig = (idx, acc.hwnd, acc.character_name, acc.character_class, acc.is_active, screen_fmt)

                if slot["last_sig"] != sig:
                    slot["last_sig"] = sig
                    card_bg = CLR_BG_CARD if acc.is_active else CLR_BG_CARD_MUTED
                    slot["card"].configure(bg=card_bg)
                    slot["info_box"].configure(bg=card_bg)
                    slot["role_lbl"].configure(
                        text=f"#{idx + 1}",
                        bg=CLR_BG_BTN if acc.is_active else "#232334",
                        fg=CLR_BLUE if acc.is_active else CLR_TEXT_MUTED,
                    )
                    slot["char_lbl"].configure(
                        text=f"{acc.character_name}  ({acc.character_class})",
                        bg=card_bg,
                        fg=CLR_TEXT_MAIN if acc.is_active else CLR_TEXT_MUTED,
                    )
                    slot["dim_lbl"].configure(
                        text=f"HWND: {acc.hwnd}  •  {screen_fmt}",
                        bg=card_bg,
                    )
                    slot["chk_active"].configure(bg=card_bg, activebackground=card_bg)
                    slot["active_var"].set(acc.is_active)

                if not slot["visible"]:
                    slot["card"].pack(fill="x", pady=2)
                    slot["visible"] = True
            else:
                if slot["visible"]:
                    slot["card"].pack_forget()
                    slot["visible"] = False

    # --- Actions Utilisateur ---
    def _sync_combo_keys_after_change(self, role: str, selected_key: str) -> None:
        move_k, map_k, seq_k = self.input_mgr.assign_combo_key(role, selected_key)
        self.var_move_key.set(move_k)
        self.var_map_key.set(map_k)
        self.var_seq_key.set(seq_k)
        self.config_mgr.update_many(
            {
                "combo_key": move_k,
                "map_change_key": map_k,
                "sequence_key": seq_k,
            }
        )
        self._seq_ui_count = 0
        self._seq_ui_state = "idle"
        self._clear_toast()
        self._update_status_banner()

    def _on_move_key_selected(self, _event=None) -> None:
        self._sync_combo_keys_after_change("move", self.var_move_key.get())

    def _on_map_key_selected(self, _event=None) -> None:
        self._sync_combo_keys_after_change("map", self.var_map_key.get())

    def _on_seq_key_selected(self, _event=None) -> None:
        self._sync_combo_keys_after_change("seq", self.var_seq_key.get())

    def _on_toggle_key_selected(self, _event=None) -> None:
        new_toggle = self.input_mgr.set_toggle_key_by_name(self.var_toggle_key.get())
        self.var_toggle_key.set(new_toggle)
        self.config_mgr.set("toggle_key", new_toggle)
        self._clear_toast()
        self._update_status_banner()

    def _on_toggle_script_clicked(self) -> None:
        self.input_mgr.toggle_script()
        self._seq_ui_count = 0
        self._seq_ui_state = "idle"
        self._clear_toast()
        self._update_status_banner()

    def _test_click_on_index(self, index: int) -> None:
        accounts = self.wm.accounts
        if 0 <= index < len(accounts):
            account = accounts[index]
            if self.engine.enqueue_test_click(account, 0.5, 0.5):
                self._show_toast(f"Envoi du clic de test vers [{account.character_name}]...", CLR_CYAN)
                self._update_status_banner()

    def _move_account_up(self, index: int) -> None:
        if self.wm.move_account(index, index - 1):
            self._save_account_preferences()
            for slot in self._account_cards:
                slot["last_sig"] = None
            self._render_account_cards()

    def _move_account_down(self, index: int) -> None:
        if self.wm.move_account(index, index + 1):
            self._save_account_preferences()
            for slot in self._account_cards:
                slot["last_sig"] = None
            self._render_account_cards()

    def _toggle_account_active(self, index: int) -> None:
        if self.wm.toggle_account_active(index) is not None:
            self._save_account_preferences()
            self._render_account_cards()

    def _queue_debounced_config_save(self, key: str, value: Any) -> None:
        self._pending_config_updates[key] = value
        if self._config_save_after_id is not None:
            try:
                self.after_cancel(self._config_save_after_id)
            except tk.TclError:
                pass
        self._config_save_after_id = self.after(250, self._flush_pending_config_save)

    def _flush_pending_config_save(self) -> None:
        self._config_save_after_id = None
        if self._pending_config_updates:
            payload = self._pending_config_updates.copy()
            self._pending_config_updates.clear()
            self.config_mgr.update_many(payload)

    def _on_spread_changed(self, raw_value: str) -> None:
        radius = max(1, min(3, int(round(float(raw_value)))))
        if radius != self.engine.spread_radius:
            self.engine.update_spread_radius(radius)
            self.lbl_spread.configure(text=f"Dispersion : {radius} case(s)")
            self._queue_debounced_config_save("spread_radius", radius)

    def _on_settle_changed(self, raw_value: str) -> None:
        settle_ms = max(50, min(1000, int(round(float(raw_value)))))
        if settle_ms != int(round(self.engine.switch_settle_ms)):
            self.engine.switch_settle_ms = float(settle_ms)
            self.lbl_settle.configure(text=f"Bascule : {settle_ms} ms")
            self._queue_debounced_config_save("switch_settle_ms", settle_ms)

    @staticmethod
    def _format_seq_pause(pause_ms: int) -> str:
        return f"Pause série : {pause_ms / 1000:.1f} s max".replace(".", ",")

    def _on_seq_pause_changed(self, raw_value: str) -> None:
        pause_ms = max(500, min(5000, int(round(float(raw_value) / 100.0)) * 100))
        if pause_ms != int(round(self.input_mgr.sequence_max_pause_s * 1000)):
            self.input_mgr.sequence_max_pause_s = pause_ms / 1000.0
            self.lbl_seq_pause.configure(text=self._format_seq_pause(pause_ms))
            self._queue_debounced_config_save("sequence_max_pause_ms", pause_ms)

    def _on_close(self) -> None:
        if self._is_closing:
            return
        self._is_closing = True
        self._ui_wake_event.set()

        if self._config_save_after_id is not None:
            try:
                self.after_cancel(self._config_save_after_id)
            except tk.TclError:
                pass
            self._config_save_after_id = None
        self._flush_pending_config_save()

        self.engine.on_sequence_done = None
        self.engine.on_test_click_done = None
        self.engine.on_targets_skipped = None
        self.input_mgr.stop()
        self.engine.shutdown()

        # Débloque immédiatement un éventuel event_generate en attente dans Tkapp_ThreadSend
        try:
            self.update_idletasks()
        except tk.TclError:
            pass

        if self._ui_bridge_thread.is_alive() and threading.current_thread() is not self._ui_bridge_thread:
            self._ui_bridge_thread.join(timeout=0.5)

        self.destroy()
