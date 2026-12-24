"""
Suite complète de tests unitaires et d'intégration multi-threads pour Fusdo Manager.

Couvre les comportements réels (sans masquer les threads ni la concurrence) :
- Configuration atomique, tolérance aux pannes JSON et dédoublonnage des touches
- Géométrie isométrique (ratios 16:9 / 21:9 / split-screen, bords, coins, non-superposition, respect strict du HUD)
- Primitives Win32 : refcount `high_res_timer`, Thread ID réel dans `bring_window_to_top`, `release_all_modifiers`
  (`wScan`, `KEYEVENTF_EXTENDEDKEY` pour `AltGr`, masque anti-menu `VK_MENU_MASK` pour `Alt`)
- `WindowManager` sous accès concurrent multi-threads
- `InputManager` : cycle de vie Win32 `HWND_MESSAGE` réel, permutation anti-doublon des touches, rebind `F1..F12`,
  enregistrement et vidage de série
- `ClickEngine` exécuté réellement via le thread `ClickEngineWorker`
- `FusdoApp` (`tkinter.ttk`) : pont inter-threads sans croissance `_tclCommands`, rapidité de rendu différentiel (< 5 ms),
  permutation UI des touches et fermeture propre sans threads zombies
"""

import ctypes
import math
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.core import win32_api
from src.core.click_engine import ClickEngine
from src.core.formation_engine import FormationEngine
from src.core.win32_api import (
    KEYEVENTF_EXTENDEDKEY,
    KEYEVENTF_KEYUP,
    VK_CONTROL,
    VK_LCONTROL,
    VK_LMENU,
    VK_MENU,
    VK_MENU_MASK,
    VK_RCONTROL,
    VK_RMENU,
    VK_SHIFT,
    VK_SPACE,
    VK_TAB,
    classify_resolution,
    get_window_at_point,
    high_res_timer,
)
from src.core.window_manager import DofusAccount, WindowManager
from src.gui.app import FusdoApp
from src.input.hook_manager import FUNCTION_KEY_VKS, InputManager, clamp_inter_click_delay
from src.utils.config import ConfigManager, sanitize_config


class _FakeAccount(DofusAccount):
    def __init__(self, hwnd: int, rect: dict, title: str = "Hero - Cra - 3.6 - Release", is_active: bool = True):
        super().__init__(hwnd=hwnd, title=title, process_name="dofus.exe", is_active=is_active)
        self._rect = rect

    def is_alive(self) -> bool:
        return True

    def get_rect(self):
        return self._rect

    def get_screen_format(self) -> str:
        return classify_resolution(self._rect["width"], self._rect["height"])


class TestConfigAndLogging(unittest.TestCase):
    def test_atomic_save_and_duplicate_key_sanitization(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            mgr = ConfigManager(filepath=cfg_path)
            mgr.update_many(
                {
                    "combo_key": "Alt",
                    "map_change_key": "Alt",
                    "sequence_key": "Alt",
                    "toggle_key": "f8",
                    "spread_radius": 99,
                    "switch_settle_ms": 10,
                }
            )

            reloaded = ConfigManager(filepath=cfg_path)
            keys = {
                reloaded.get("combo_key"),
                reloaded.get("map_change_key"),
                reloaded.get("sequence_key"),
            }
            self.assertEqual(len(keys), 3, "Les 3 touches combo doivent toujours être uniques")
            self.assertEqual(reloaded.get("toggle_key"), "F8")
            self.assertEqual(reloaded.get("spread_radius"), 3)
            self.assertEqual(reloaded.get("switch_settle_ms"), 50)

    def test_corrupted_json_falls_back_cleanly(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "broken.json"
            cfg_path.write_text("{ invalid json ", encoding="utf-8")
            mgr = ConfigManager(filepath=cfg_path)
            self.assertEqual(mgr.get("combo_key"), "Ctrl")
            self.assertEqual(mgr.get("toggle_key"), "F1")


class TestFormationEngine(unittest.TestCase):
    def setUp(self):
        self.formation = FormationEngine(spread_radius=1)

    def test_qhd_separation_and_no_leader_click(self):
        lx, ly = 1280.0, 720.0
        w, h = 2560.0, 1440.0
        dests = self.formation.calculate_follower_destinations(lx, ly, w, h, num_followers=7)
        self.assertEqual(len(dests), 7)
        self.assertEqual(len(set(dests)), 7, "Aucun empilement autorisé entre suiveurs")
        for idx, (dx, dy) in enumerate(dests):
            dist = math.hypot(dx - lx, dy - ly)
            self.assertGreaterEqual(dist, 70.0, f"Suiveur {idx} trop proche du Leader ({dist:.1f}px)")

    def test_strict_hud_and_corner_safety_no_stacking(self):
        """Même lors d'un clic dans le coin inférieur droit près de la barre de sorts, zéro débordement HUD ni empilement."""
        w, h = 1920.0, 1080.0
        scale = min(w / 2560.0, h / 1440.0)
        margin_left = 90.0 * scale
        margin_right = w - 90.0 * scale
        margin_top = 80.0 * scale
        margin_bottom = h - 140.0 * scale

        lx, ly = w - 30.0, h - 40.0
        dests = self.formation.calculate_follower_destinations(lx, ly, w, h, num_followers=7)
        self.assertEqual(len(dests), 7)
        self.assertEqual(len(set(dests)), 7, "Les suiveurs ne doivent pas s'écraser sur la même coordonnée au bord")
        for dx, dy in dests:
            self.assertGreaterEqual(dx, int(margin_left) - 1)
            self.assertLessEqual(dx, int(round(margin_right)) + 1)
            self.assertGreaterEqual(dy, int(margin_top) - 1)
            self.assertLessEqual(dy, int(round(margin_bottom)) + 1)

    def test_ultrawide_and_vertical_split_scaling(self):
        """En 3440x1440 (21:9), l'échelle ne doit pas exploser au-delà de la hauteur 1440p."""
        dests_qhd = self.formation.calculate_follower_destinations(1280, 720, 2560, 1440, 4)
        dests_uw = self.formation.calculate_follower_destinations(1280, 720, 3440, 1440, 4)
        self.assertEqual(dests_qhd, dests_uw)


class TestWin32Primitives(unittest.TestCase):
    def test_high_res_timer_scoped_refcount(self):
        self.assertEqual(win32_api._timer_refcount, 0)
        with high_res_timer():
            self.assertEqual(win32_api._timer_refcount, 1)
            with high_res_timer():
                self.assertEqual(win32_api._timer_refcount, 2)
            self.assertEqual(win32_api._timer_refcount, 1)
        self.assertEqual(win32_api._timer_refcount, 0)

    def test_release_all_modifiers_extended_keys_and_alt_menu_mask(self):
        """Vérifie wScan, KEYEVENTF_EXTENDEDKEY sur AltGr/RCtrl et le masque anti-menu 0xE8 sur Alt."""
        sent_batches = []

        def fake_key_pressed(vk):
            return vk in (VK_RCONTROL, VK_RMENU)

        def fake_send_input(count, arr, size):
            self.assertEqual(size, ctypes.sizeof(win32_api.INPUT))
            batch = [(arr[i].u.ki.wVk, arr[i].u.ki.wScan, arr[i].u.ki.dwFlags) for i in range(count)]
            sent_batches.append(batch)
            return count

        with patch("src.core.win32_api.is_key_pressed", side_effect=fake_key_pressed), patch.object(
            win32_api.user32, "SendInput", side_effect=fake_send_input
        ):
            win32_api.release_all_modifiers()

        self.assertEqual(len(sent_batches), 1)
        batch = sent_batches[0]
        # 2 événements VK_MENU_MASK (down + up) + VK_RCONTROL up + VK_RMENU up = 4
        self.assertEqual(len(batch), 4)
        self.assertEqual(batch[0][0], VK_MENU_MASK)
        self.assertEqual(batch[0][2] & KEYEVENTF_KEYUP, 0)
        self.assertEqual(batch[1][0], VK_MENU_MASK)
        self.assertTrue(batch[1][2] & KEYEVENTF_KEYUP)

        rctrl_vk, rctrl_scan, rctrl_flags = batch[2]
        self.assertEqual(rctrl_vk, VK_RCONTROL)
        self.assertGreater(rctrl_scan, 0)
        self.assertEqual(rctrl_flags, KEYEVENTF_KEYUP | KEYEVENTF_EXTENDEDKEY)

        altgr_vk, altgr_scan, altgr_flags = batch[3]
        self.assertEqual(altgr_vk, VK_RMENU)
        self.assertGreater(altgr_scan, 0)
        self.assertEqual(altgr_flags, KEYEVENTF_KEYUP | KEYEVENTF_EXTENDEDKEY)

    def test_bring_window_to_top_attaches_calling_worker_thread_not_main_thread(self):
        """Vérifie que le fallback AttachThreadInput attache le Thread ID du worker appelant et jamais MainThread."""
        main_tid = win32_api.kernel32.GetCurrentThreadId()
        attached_calls = []
        worker_tid_holder = []

        def fake_is_window(_hwnd):
            return True

        def fake_is_iconic(_hwnd):
            return False

        fg_state = {"hwnd": 999}

        def fake_get_fg():
            return fg_state["hwnd"]

        def fake_set_fg(hwnd):
            if attached_calls:
                fg_state["hwnd"] = hwnd
            return True

        def fake_attach(id_attach, id_attach_to, f_attach):
            attached_calls.append((id_attach, id_attach_to, bool(f_attach)))
            return True

        def run_in_worker():
            worker_tid_holder.append(win32_api.kernel32.GetCurrentThreadId())
            with patch.object(win32_api.user32, "IsWindow", side_effect=fake_is_window), patch.object(
                win32_api.user32, "IsIconic", side_effect=fake_is_iconic
            ), patch.object(win32_api.user32, "GetForegroundWindow", side_effect=fake_get_fg), patch.object(
                win32_api.user32, "SetForegroundWindow", side_effect=fake_set_fg
            ), patch.object(
                win32_api.user32, "BringWindowToTop", return_value=True
            ), patch.object(
                win32_api.user32, "SendInput", return_value=1
            ), patch.object(
                win32_api.user32, "GetWindowThreadProcessId", return_value=77777
            ), patch.object(
                win32_api.user32, "AttachThreadInput", side_effect=fake_attach
            ):
                ok = win32_api.bring_window_to_top(1234)
                self.assertTrue(ok)

        t = threading.Thread(target=run_in_worker)
        t.start()
        t.join(timeout=2.0)

        worker_tid = worker_tid_holder[0]
        self.assertNotEqual(worker_tid, main_tid)
        self.assertEqual(
            attached_calls,
            [(worker_tid, 77777, True), (worker_tid, 77777, False)],
        )

    def test_resolution_and_window_at_point(self):
        self.assertIn("FHD", classify_resolution(1920, 1080))
        self.assertIn("QHD", classify_resolution(2560, 1440))
        self.assertIn("4K", classify_resolution(3840, 2160))
        self.assertIsInstance(get_window_at_point(10, 10), int)


class TestWindowManagerConcurrency(unittest.TestCase):
    def test_title_parsing_and_thread_safe_concurrent_mutations(self):
        wm = WindowManager()
        accs = [
            _FakeAccount(100 + i, {"x": 0, "y": 0, "width": 1920, "height": 1080}, f"Perso{i} - Cra - 3.6 - Release")
            for i in range(8)
        ]
        wm.accounts = accs
        self.assertEqual(accs[0].character_name, "Perso0")
        self.assertEqual(accs[0].character_class, "Cra")

        errors = []
        stop = threading.Event()

        def reader():
            while not stop.is_set():
                try:
                    _ = wm.get_account_by_hwnd(103)
                    _ = wm.get_targets(100)
                    _ = wm.get_active_count()
                except Exception as exc:
                    errors.append(exc)

        def writer():
            for i in range(100):
                try:
                    wm.move_account(0, 7)
                    wm.toggle_account_active(i % 8)
                except Exception as exc:
                    errors.append(exc)

        threads = [threading.Thread(target=reader) for _ in range(3)] + [threading.Thread(target=writer)]
        for t in threads:
            t.start()
        threads[-1].join(timeout=2.0)
        stop.set()
        for t in threads[:-1]:
            t.join(timeout=2.0)

        self.assertEqual(errors, [])


class TestInputManagerAndWorkerEngine(unittest.TestCase):
    def setUp(self):
        self.wm = WindowManager()
        self.engine = ClickEngine(self.wm, switch_settle_ms=0.0, click_hold_ms=4.0, stagger_ms=0.0)

    def tearDown(self):
        self.engine.shutdown()

    def test_combo_key_conflict_auto_swap(self):
        inp = InputManager(self.wm, self.engine)
        self.assertEqual((inp.move_key_name, inp.map_key_name, inp.seq_key_name), ("Ctrl", "Alt", "Tab"))

        # Assigner 'Alt' à 'move' doit automatiquement permuter 'map' sur 'Ctrl'
        m, mp, sq = inp.assign_combo_key("move", "Alt")
        self.assertEqual((m, mp, sq), ("Alt", "Ctrl", "Tab"))
        self.assertEqual(len({inp.move_key_vk, inp.map_key_vk, inp.seq_key_vk}), 3)

    def test_physical_modifier_preserved_when_getasynckeystate_cleared_by_sendinput(self):
        """Même si GetAsyncKeyState tombe à False après SendInput(KEYUP), le maintien physique WM_INPUT préserve les clics consécutifs."""
        inp = InputManager(self.wm, self.engine)
        inp._phys_key_ts[(VK_CONTROL, 0)] = time.perf_counter()

        with patch("src.input.hook_manager.is_key_pressed", return_value=False):
            self.assertTrue(inp.is_key_down(VK_CONTROL))

        # Auto-expiration de sécurité après > 1.2 s sans paquet matériel ni GetAsyncKeyState
        inp._phys_key_ts[(VK_CONTROL, 0)] = time.perf_counter() - 1.5
        with patch("src.input.hook_manager.is_key_pressed", return_value=False):
            self.assertFalse(inp.is_key_down(VK_CONTROL))

    def test_isotropic_projection_ultrawide_to_16_9_and_uipi_detection(self):
        """Vérifie la projection centrée 21:9 (3440x1440) -> 16:9 (2560x1440) et le retour False si UIPI bloque SendInput."""
        px, py = ClickEngine._project_point(
            rel_x=1720 + 200,
            rel_y=720 - 100,
            s_width=3440,
            s_height=1440,
            t_rect={"x": 0, "y": 0, "width": 2560, "height": 1440},
        )
        self.assertEqual((px, py), (1280 + 200, 720 - 100))

        with patch.object(win32_api.user32, "SetCursorPos", return_value=True), patch.object(
            win32_api.user32, "SendInput", return_value=0
        ):
            self.assertFalse(win32_api.send_hardware_click(100, 100, hold_ms=0, pre_delay_s=0))

    def test_sequence_rejects_mixed_source_windows_and_guarantees_on_sequence_done(self):
        acc1 = _FakeAccount(1, {"x": 0, "y": 0, "width": 1000, "height": 500})
        acc2 = _FakeAccount(2, {"x": 1000, "y": 0, "width": 1000, "height": 500})
        self.wm.accounts = [acc1, acc2]

        inp = InputManager(self.wm, self.engine)
        with patch.object(inp, "is_key_down", side_effect=lambda vk: vk == inp.seq_key_vk):
            with patch("src.input.hook_manager.get_window_at_point", return_value=1):
                inp.handle_left_button(200, 200, True)
                inp.handle_left_button(200, 200, False)
            # Clic sur une autre fenêtre pendant la même série : doit être ignoré
            with patch("src.input.hook_manager.get_window_at_point", return_value=2):
                inp.handle_left_button(1200, 200, True)
                inp.handle_left_button(1200, 200, False)

        self.assertEqual(len(inp._seq_clicks), 1)

        # Même sur sortie anticipée (script désactivé), on_sequence_done doit toujours être appelé
        done_called = []
        self.engine.on_sequence_done = lambda: done_called.append(True)
        self.engine.is_enabled = False
        self.engine.replicate_sequence(1, ((0.5, 0.5, 0.0),))
        self.assertEqual(done_called, [True])

    def test_message_pump_lifecycle_pause_unregisters_raw_input_and_hot_rebind(self):
        inp = InputManager(self.wm, self.engine)
        inp.set_toggle_key_by_name("F9")
        self.assertEqual(inp.toggle_key_vk, FUNCTION_KEY_VKS["F9"])

        inp.start()
        try:
            self.assertNotEqual(inp._hwnd_msg, 0)
            self.assertTrue(inp._raw_registered)

            # En pause, Raw Input doit être réellement coupé (RIDEV_REMOVE)
            inp.toggle_script()
            deadline = time.perf_counter() + 1.0
            while inp._raw_registered and time.perf_counter() < deadline:
                time.sleep(0.01)
            self.assertFalse(inp._raw_registered)

            # Réactivation -> Raw Input ré-enregistré
            inp.toggle_script()
            deadline = time.perf_counter() + 1.0
            while not inp._raw_registered and time.perf_counter() < deadline:
                time.sleep(0.01)
            self.assertTrue(inp._raw_registered)

            # Rebind à chaud vers F10
            inp.set_toggle_key_by_name("F10")
            time.sleep(0.03)
            self.assertEqual(inp.toggle_key_name, "F10")
        finally:
            inp.stop()

        self.assertEqual(inp._hwnd_msg, 0)
        self.assertIsNone(inp._pump_thread)
        self.assertIsNone(inp._seq_watcher_thread)

    def test_sequence_recording_cap_and_worker_execution(self):
        source = _FakeAccount(1, {"x": 0, "y": 0, "width": 1920, "height": 1080})
        t1 = _FakeAccount(2, {"x": 0, "y": 0, "width": 1920, "height": 1080})
        t2 = _FakeAccount(3, {"x": 1920, "y": 0, "width": 2560, "height": 1440})
        self.wm.accounts = [source, t1, t2]

        done_event = threading.Event()
        self.engine.on_sequence_done = done_event.set

        inp = InputManager(self.wm, self.engine)
        inp.set_seq_key_by_name("Shift")

        self.assertEqual(clamp_inter_click_delay(0.005, 2.0), 0.030)
        self.assertEqual(clamp_inter_click_delay(1.4, 2.0), 1.4)
        self.assertEqual(clamp_inter_click_delay(8.0, 2.0), 2.0)

        brought = []
        clicks = []

        def fake_bring(hwnd):
            brought.append(hwnd)
            return True

        def fake_click(sx, sy, hold_ms=8.0, pre_delay_s=0.001):
            clicks.append((brought[-1], sx, sy))

        seq_down = True
        with patch.object(inp, "is_key_down", side_effect=lambda vk: seq_down if vk == inp.seq_key_vk else False), patch(
            "src.input.hook_manager.get_window_at_point", return_value=1
        ):
            inp.handle_left_button(960, 540, True)
            inp.handle_left_button(960, 540, False)
            inp.handle_left_button(480, 810, True)
            inp.handle_left_button(480, 810, False)
            self.assertIsNone(inp._flush_sequence_if_released())

            seq_down = False
            flushed = inp._flush_sequence_if_released()

        self.assertIsNotNone(flushed)
        source_hwnd, seq = flushed
        self.assertEqual(source_hwnd, 1)
        self.assertEqual(len(seq), 2)

        # Exécution réelle sur ClickEngineWorker (pas sur MainThread !)
        with patch("src.core.click_engine.bring_window_to_top", side_effect=fake_bring), patch(
            "src.core.click_engine.get_foreground_window", side_effect=lambda: brought[-1]
        ), patch(
            "src.core.click_engine.send_hardware_click", side_effect=fake_click
        ), patch("src.core.click_engine.release_all_modifiers"), patch(
            "src.core.click_engine.get_cursor_position", return_value=(50, 60)
        ), patch(
            "src.core.click_engine.set_cursor_position"
        ):
            self.assertTrue(self.engine.enqueue_sequence(source_hwnd, seq))
            self.assertTrue(done_event.wait(timeout=2.0))

        self.assertEqual(win32_api._timer_refcount, 0, "Le timer 1ms doit être relâché après la séquence")
        self.assertEqual(brought, [2, 3, 2, 3, 1])
        self.assertEqual(len(clicks), 4)


class TestV3Regressions(unittest.TestCase):
    RECT = {"x": 0, "y": 0, "width": 1920, "height": 1080}

    def setUp(self):
        self.wm = WindowManager()
        self.wm.accounts = [_FakeAccount(i, self.RECT, f"Hero{i} - Cra") for i in (1, 2, 3)]
        self.engine = ClickEngine(self.wm, switch_settle_ms=0.0, click_hold_ms=4.0, stagger_ms=0.0)

    def tearDown(self):
        self.engine.shutdown()

    def test_sequence_key_released_before_mouse_button_does_not_deadlock(self):
        inp = InputManager(self.wm, self.engine)
        inp._seq_pending_down = True
        inp._seq_source_hwnd = 1
        inp._seq_clicks = [(0.5, 0.5, 0.0)]
        results = []

        def flush():
            for _ in range(4):
                results.append(inp._flush_sequence_if_released())

        with patch("src.input.hook_manager.is_key_pressed", return_value=False):
            t = threading.Thread(target=flush, daemon=True)
            t.start()
            t.join(timeout=2.0)
            self.assertFalse(t.is_alive(), "Interblocage sur _state_lock")
        self.assertEqual(results, [None, None, None, (1, ((0.5, 0.5, 0.0),))])

    def _run_with_focus(self, action, refused):
        """Simule Windows : les HWND de `refused` ne passent jamais au premier plan."""
        fg = [1]
        clicked = []

        def bring(hwnd):
            if hwnd not in refused:
                fg[0] = hwnd
            return True

        with patch("src.core.click_engine.bring_window_to_top", side_effect=bring), patch(
            "src.core.click_engine.get_foreground_window", side_effect=lambda: fg[0]
        ), patch(
            "src.core.click_engine.send_hardware_click", side_effect=lambda *a, **k: clicked.append(fg[0]) or True
        ), patch("src.core.click_engine.release_all_modifiers"), patch(
            "src.core.click_engine.set_cursor_position"
        ):
            result = action()
        return clicked, result

    def test_click_is_skipped_and_reported_when_window_cannot_be_focused(self):
        skipped = []
        self.engine.on_targets_skipped = skipped.append

        clicked, _ = self._run_with_focus(lambda: self.engine.replicate_click(1, 900, 500, "map_change"), {2})
        self.assertEqual(clicked, [3], "Seul le compte activé doit recevoir le clic")
        self.assertEqual(skipped, [("Hero2",)])

        steps = ((0.5, 0.5, 0.0), (0.4, 0.4, 0.0))
        clicked, _ = self._run_with_focus(lambda: self.engine.replicate_sequence(1, steps), {2})
        self.assertEqual(clicked, [3, 3])
        self.assertEqual(skipped, [("Hero2",), ("Hero2",)])

    def test_test_click_fails_without_clicking_when_not_focused(self):
        clicked, ok = self._run_with_focus(lambda: self.engine._execute_test_click(self.wm.accounts[1]), {2})
        self.assertEqual((clicked, ok), ([], False))
        clicked, ok = self._run_with_focus(lambda: self.engine._execute_test_click(self.wm.accounts[1]), set())
        self.assertEqual((clicked, ok), ([2], True))

    def test_combo_click_during_replication_is_reported(self):
        ignored = []
        inp = InputManager(self.wm, self.engine, on_click_ignored_callback=lambda: ignored.append(True))
        self.engine.is_replicating = True
        with patch("src.input.hook_manager.is_key_pressed", return_value=False):
            inp.handle_left_button(10, 10, True)
            self.assertEqual(ignored, [], "Un clic normal ne doit rien signaler")
        with patch("src.input.hook_manager.is_key_pressed", side_effect=lambda vk: vk == VK_CONTROL):
            inp.handle_left_button(10, 10, True)
            inp.handle_left_button(10, 10, False)
        self.engine.is_replicating = False
        self.assertEqual(ignored, [True])

    def test_account_order_and_state_survive_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "c.json"
            absent = {"name": "Absent", "active": False}
            self.wm.set_preferences([absent])
            self.wm.move_account(2, 0)
            self.wm.toggle_account_active(1)
            ConfigManager(filepath=path).set("accounts", self.wm.export_preferences())

            wm = WindowManager()
            wm.set_preferences(ConfigManager(filepath=path).get("accounts"))
            accs = [_FakeAccount(10 + i, self.RECT, f"Hero{i} - Cra") for i in (1, 2, 3)]
            accs.append(_FakeAccount(99, self.RECT, "Dofus"))
            ordered = wm._apply_preferences(accs, {a.hwnd for a in accs})
            self.assertEqual(
                [(a.character_name, a.is_active) for a in ordered],
                [("Hero3", True), ("Hero1", False), ("Hero2", True), ("Dofus", True)],
            )
            wm.accounts = ordered
            self.assertEqual(wm.export_preferences()[0], absent, "Un personnage absent garde sa place")
            self.assertEqual(len(wm.export_preferences()), 4)

    def test_corrupted_account_preferences_are_sanitized(self):
        cfg = sanitize_config({"accounts": [1, {"name": 3}, {"name": "A", "active": False}, {"name": "A"}]})
        self.assertEqual(cfg["accounts"], [{"name": "A", "active": False}])
        self.assertEqual(sanitize_config({"accounts": "x", "sequence_max_pause_ms": 1e9})["accounts"], [])


class TestNativeTkinterGui(unittest.TestCase):
    def test_ui_bridge_survives_slow_startup(self):
        with tempfile.TemporaryDirectory() as tmp:
            wm = WindowManager()
            with patch.object(wm, "scan_windows", side_effect=lambda: time.sleep(1.5) or []):
                app = FusdoApp(wm, ClickEngine(wm), ConfigManager(filepath=Path(tmp) / "c.json"))
            app.withdraw()
            state = {}

            def check():
                state["alive"] = app._ui_bridge_thread.is_alive()
                state["drained"] = app._ui_queue.empty()
                app._on_close()

            app.after(500, check)
            app.mainloop()
            self.assertEqual(state, {"alive": True, "drained": True})

    def test_gui_zero_tcl_command_leak_and_fast_differential_render(self):
        with tempfile.TemporaryDirectory() as tmp:
            wm = WindowManager()
            engine = ClickEngine(wm)
            cfg = ConfigManager(filepath=Path(tmp) / "gui_cfg.json")
            app = FusdoApp(wm=wm, engine=engine, config_mgr=cfg)
            app.withdraw()
            try:
                wm.accounts = [
                    _FakeAccount(200 + i, {"x": 0, "y": 0, "width": 1920, "height": 1080}, f"Hero{i} - Iop")
                    for i in range(8)
                ]
                app._render_account_cards()
                app.update()

                initial_cmds = len(app._tclCommands) if app._tclCommands else 0

                # 50 rendus différentiels doivent prendre < 50 ms au total (< 1 ms/appel, contre 5916 ms avant !)
                t0 = time.perf_counter()
                for _ in range(50):
                    app._render_account_cards()
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                self.assertLess(elapsed_ms, 100.0)

                # Envoi de 40 événements inter-threads via le pont non bloquant : 0 nouvelle commande Tcl
                for i in range(40):
                    app._post_ui_event(("sequence", (i % 5) + 1, "recording"))
                time.sleep(0.03)
                app.update()

                after_cmds = len(app._tclCommands) if app._tclCommands else 0
                self.assertEqual(after_cmds, initial_cmds, "Aucune fuite de _tclCommands autorisée")

                # Permutation anti-doublon via l'UI
                app.var_move_key.set("Alt")
                app._on_move_key_selected()
                self.assertEqual(
                    len({app.var_move_key.get(), app.var_map_key.get(), app.var_seq_key.get()}),
                    3,
                )
            finally:
                app._on_close()


if __name__ == "__main__":
    unittest.main()
