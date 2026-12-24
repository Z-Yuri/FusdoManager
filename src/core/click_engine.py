"""
Moteur de réplication de clics pour Dofus Unity (Fusdo Manager).

Garanties performance & thread-safety :
- Worker thread unique persistant (0 création de thread par clic, 0 réveil au repos)
- Timer haute résolution (1 ms) activé UNIQUEMENT pendant une réplication effective (`with high_res_timer():`)
- Relâchement matériel vérifié avant chaque clic suiveur (protège contre l'auto-repeat clavier en cours de boucle)
- Aucun clic envoyé si la fenêtre cible n'est pas réellement au premier plan (sinon compte ignoré et signalé)
- Test Clic exécuté de manière asynchrone sur le worker (zéro gel du thread GUI Tkinter)
- Factorisation propre entre clic unitaire (`move` / `map_change`) et séquence (`replicate_sequence`)
"""

import queue
import random
import threading
import time
from typing import Callable, List, Optional, Sequence, Tuple

from ..utils.logger import get_logger
from .formation_engine import FormationEngine
from .win32_api import (
    SW_RESTORE,
    bring_window_to_top,
    get_cursor_position,
    get_foreground_window,
    high_res_timer,
    release_all_modifiers,
    send_hardware_click,
    set_cursor_position,
    user32,
)
from .window_manager import DofusAccount, WindowManager

logger = get_logger("click_engine")

SequenceStep = Tuple[float, float, float]  # (norm_x, norm_y, delay_before_s)
TargetEntry = Tuple[DofusAccount, dict, int]


class ClickEngine:
    """Moteur de réplication de clics réactif avec worker dédié et timer noyau borné."""

    def __init__(
        self,
        window_manager: WindowManager,
        switch_settle_ms: float = 50.0,
        click_hold_ms: float = 8.0,
        stagger_ms: float = 2.0,
        on_sequence_done: Optional[Callable[[], None]] = None,
        on_test_click_done: Optional[Callable[[str, bool], None]] = None,
        on_targets_skipped: Optional[Callable[[Tuple[str, ...]], None]] = None,
    ):
        self.wm = window_manager
        self.is_enabled: bool = True

        self.spread_radius: int = 1
        self.formation_engine = FormationEngine(spread_radius=self.spread_radius)

        self.switch_settle_ms: float = max(0.0, float(switch_settle_ms))
        self.click_hold_ms: float = max(1.0, float(click_hold_ms))
        self.stagger_ms: float = max(0.0, float(stagger_ms))
        self.on_sequence_done = on_sequence_done
        self.on_test_click_done = on_test_click_done
        self.on_targets_skipped = on_targets_skipped
        # Comptes ignorés pendant la réplication en cours (accédé uniquement sous `_lock`)
        self._skipped_names: List[str] = []

        self._lock = threading.Lock()
        self.is_replicating: bool = False

        self._queue: queue.Queue = queue.Queue(maxsize=4)
        self._stop_event = threading.Event()
        self._worker = threading.Thread(
            target=self._worker_loop,
            daemon=True,
            name="ClickEngineWorker",
        )
        self._worker.start()

    def _worker_loop(self) -> None:
        """Boucle bloquante (0 % CPU au repos) traitant clics, séquences et tests."""
        while not self._stop_event.is_set():
            item = self._queue.get()
            if item is None:
                self._queue.task_done()
                break
            try:
                kind = item[0]
                if kind == "click":
                    _, source_hwnd, screen_x, screen_y, action_mode = item
                    self.replicate_click(source_hwnd, screen_x, screen_y, action_mode)
                elif kind == "sequence":
                    _, source_hwnd, sequence = item
                    self.replicate_sequence(source_hwnd, sequence)
                elif kind == "test_click":
                    _, account, rx, ry = item
                    ok = self._execute_test_click(account, rx, ry)
                    if self.on_test_click_done is not None:
                        try:
                            self.on_test_click_done(account.character_name, ok)
                        except Exception:
                            logger.exception("Erreur dans on_test_click_done")
            except Exception:
                logger.exception("Erreur inattendue dans ClickEngineWorker")
            finally:
                self._queue.task_done()

    def enqueue_click(
        self,
        source_hwnd: int,
        screen_x: int,
        screen_y: int,
        action_mode: str = "move",
    ) -> bool:
        """Enfile un clic sans créer de thread. Ignore si une réplication est déjà en cours."""
        if (
            self._stop_event.is_set()
            or not self.is_enabled
            or self.is_replicating
            or not self._queue.empty()
        ):
            return False
        try:
            self._queue.put_nowait(("click", source_hwnd, screen_x, screen_y, action_mode))
            return True
        except queue.Full:
            return False

    def enqueue_sequence(self, source_hwnd: int, sequence: Sequence[SequenceStep]) -> bool:
        """Enfile une séquence de clics enregistrée à reproduire sur les suiveurs."""
        if self._stop_event.is_set() or not self.is_enabled or not sequence:
            return False
        try:
            self._queue.put_nowait(("sequence", source_hwnd, tuple(sequence)))
            return True
        except queue.Full:
            return False

    def enqueue_test_click(
        self,
        account: DofusAccount,
        client_ratio_x: float = 0.5,
        client_ratio_y: float = 0.5,
    ) -> bool:
        """Enfile un clic de test sur le worker afin de ne jamais bloquer le thread GUI."""
        if self._stop_event.is_set() or self.is_replicating:
            return False
        try:
            self._queue.put_nowait(("test_click", account, client_ratio_x, client_ratio_y))
            return True
        except queue.Full:
            return False

    def shutdown(self) -> None:
        """Arrête proprement le worker thread et attend sa terminaison déterministe."""
        self._stop_event.set()
        while True:
            try:
                self._queue.get_nowait()
                self._queue.task_done()
            except queue.Empty:
                break
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            pass
        if self._worker.is_alive() and threading.current_thread() is not self._worker:
            self._worker.join(timeout=1.5)

    def update_spread_radius(self, radius: int) -> None:
        """Met à jour le rayon de dispersion en cases."""
        self.spread_radius = max(1, min(3, int(radius)))
        self.formation_engine.spread_radius = self.spread_radius

    @staticmethod
    def _collect_target_entries(targets: Sequence[DofusAccount]) -> List[TargetEntry]:
        """Restaure les fenêtres minimisées puis pré-calcule rectangles clients et rayon de jitter."""
        entries: List[TargetEntry] = []
        for target in targets:
            if target.hwnd and user32.IsIconic(target.hwnd):
                user32.ShowWindow(target.hwnd, SW_RESTORE)
            t_rect = target.get_rect()
            if t_rect and t_rect["width"] > 4 and t_rect["height"] > 4:
                max_jitter = max(2, min(4, int(round(2.5 * (t_rect["width"] / 1920.0)))))
                entries.append((target, t_rect, max_jitter))
        return entries

    @staticmethod
    def _project_point(
        rel_x: float,
        rel_y: float,
        s_width: int,
        s_height: int,
        t_rect: dict,
    ) -> Tuple[int, int]:
        """
        Projette un point de la fenêtre source vers une fenêtre cible.
        Si les ratios d'aspect diffèrent (ex: 21:9 Ultrawide <-> 16:9), utilise une projection
        isotrope centrée calée sur le viewport Unity afin de préserver la grille isométrique.
        """
        t_width = t_rect["width"]
        t_height = t_rect["height"]
        s_aspect = s_width / float(s_height)
        t_aspect = t_width / float(t_height)

        if abs(s_aspect - t_aspect) <= 0.05:
            px = t_rect["x"] + rel_x * (t_width / float(s_width))
            py = t_rect["y"] + rel_y * (t_height / float(s_height))
        else:
            s_scale = min(s_width / 2560.0, s_height / 1440.0)
            t_scale = min(t_width / 2560.0, t_height / 1440.0)
            ratio = t_scale / max(0.01, s_scale)
            dx = rel_x - (s_width * 0.5)
            dy = rel_y - (s_height * 0.5)
            px = t_rect["x"] + (t_width * 0.5) + dx * ratio
            py = t_rect["y"] + (t_height * 0.5) + dy * ratio

        return int(round(px)), int(round(py))

    @staticmethod
    def _apply_jitter(base_x: int, base_y: int, rect: dict, max_jitter: int) -> Tuple[int, int]:
        """Applique une micro-dispersion triangulaire bornée à l'intérieur de la zone cliente."""
        jx = int(round(random.triangular(-max_jitter, max_jitter, 0.0)))
        jy = int(round(random.triangular(-max_jitter, max_jitter, 0.0)))
        min_x = rect["x"] + 2
        max_x = max(min_x, rect["x"] + rect["width"] - 3)
        min_y = rect["y"] + 2
        max_y = max(min_y, rect["y"] + rect["height"] - 3)
        return max(min_x, min(max_x, base_x + jx)), max(min_y, min(max_y, base_y + jy))

    def _is_interrupted(self) -> bool:
        return self._stop_event.is_set() or not self.is_enabled

    def _focus_target(self, hwnd: int, settle_s: float) -> bool:
        """
        Met `hwnd` au premier plan (2 essais). L'état est vérifié APRÈS le délai de bascule, car
        Windows peut activer la fenêtre avec un léger retard sur SetForegroundWindow.
        """
        for _ in range(2):
            bring_window_to_top(hwnd)
            if settle_s > 0 and not self._interruptible_sleep(settle_s):
                return False
            if get_foreground_window() == hwnd:
                return True
        return False

    def _report_skipped_targets(self) -> None:
        """Signale une seule fois par réplication les comptes qui n'ont pas pu recevoir le clic."""
        if not self._skipped_names:
            return
        names = tuple(dict.fromkeys(self._skipped_names))
        self._skipped_names.clear()
        logger.warning("Clic non envoyé, fenêtre impossible à activer : %s", ", ".join(names))
        if self.on_targets_skipped is not None:
            try:
                self.on_targets_skipped(names)
            except Exception:
                logger.exception("Erreur dans on_targets_skipped")

    def _perform_target_click(
        self,
        target: DofusAccount,
        target_x: int,
        target_y: int,
        base_settle_s: float,
        base_hold_ms: float,
    ) -> bool:
        """
        Bascule sur `target`, s'assure qu'aucun modificateur n'est actif et clique.
        Si la fenêtre ne passe pas au premier plan, le compte est ignoré : cliquer quand même
        enverrait le clic à un autre personnage. Retourne False uniquement si interrompu.
        """
        settle_s = 0.0
        if base_settle_s > 0:
            settle_s = max(0.005, base_settle_s * random.uniform(0.90, 1.15) + random.uniform(0.0, 0.003))
        if not self._focus_target(target.hwnd, settle_s):
            if self._is_interrupted():
                return False
            self._skipped_names.append(target.character_name)
            return True

        # Vérifie et relâche tout modificateur ré-enfoncé par l'auto-repeat matériel clavier
        release_all_modifiers()

        hold_ms = max(4.0, base_hold_ms * random.uniform(0.85, 1.30) + random.uniform(0.0, 2.5))
        pre_delay_s = random.uniform(0.001, 0.0025)
        send_hardware_click(target_x, target_y, hold_ms=hold_ms, pre_delay_s=pre_delay_s)
        return True

    def _dispatch_pass(
        self,
        target_entries: Sequence[TargetEntry],
        coords_per_target: Sequence[Tuple[int, int]],
        base_settle_s: float,
        base_hold_ms: float,
        base_stagger_s: float,
        is_final_pass: bool,
    ) -> bool:
        """Envoie une passe de clics à tous les suiveurs. Retourne False si interrompu."""
        last_idx = len(target_entries) - 1
        for idx, (target, t_rect, max_jitter) in enumerate(target_entries):
            if self._stop_event.is_set() or not self.is_enabled:
                return False

            raw_x, raw_y = coords_per_target[idx]
            tx, ty = self._apply_jitter(raw_x, raw_y, t_rect, max_jitter)

            if not self._perform_target_click(target, tx, ty, base_settle_s, base_hold_ms):
                return False

            if base_stagger_s > 0 and not (is_final_pass and idx == last_idx):
                stagger_s = max(0.001, base_stagger_s * random.uniform(0.85, 1.25))
                if not self._interruptible_sleep(stagger_s):
                    return False
        return True

    def _restore_initial_window(
        self,
        source_hwnd: int,
        orig_cursor: Tuple[int, int],
        base_settle_s: float,
    ) -> None:
        """
        Restaure le focus sur la fenêtre initiale et replace le curseur sans re-cliquer
        ni injecter de KEYUP parasite sur la fenêtre source.
        """
        if base_settle_s > 0:
            self._interruptible_sleep(min(0.012, max(0.004, base_settle_s * 0.4)))
        bring_window_to_top(source_hwnd)
        set_cursor_position(orig_cursor[0], orig_cursor[1])

    def _interruptible_sleep(self, seconds: float) -> bool:
        """Attend `seconds` sauf arrêt du moteur ou mise en pause. Retourne False si interrompu."""
        if seconds <= 0:
            return not (self._stop_event.is_set() or not self.is_enabled)
        if seconds <= 0.05:
            return not self._stop_event.wait(seconds) and self.is_enabled

        deadline = time.perf_counter() + seconds
        while True:
            if self._stop_event.is_set() or not self.is_enabled:
                return False
            remaining = deadline - time.perf_counter()
            if remaining <= 0:
                return True
            if self._stop_event.wait(min(remaining, 0.05)):
                return False

    def replicate_click(
        self,
        source_hwnd: int,
        screen_x: int,
        screen_y: int,
        action_mode: str = "move",
    ) -> None:
        """
        Réplique un clic combo depuis `source_hwnd` vers toutes les autres fenêtres Dofus actives :
        - 'move' : dispersion isométrique sans superposition ni débordement HUD
        - 'map_change' : projection proportionnelle exacte avec micro-jitter
        """
        if not self.is_enabled or not self._lock.acquire(blocking=False):
            return

        try:
            self.is_replicating = True
            source = self.wm.get_account_by_hwnd(source_hwnd)
            if not source:
                return

            source_rect = source.get_rect()
            if not source_rect or source_rect["width"] <= 0 or source_rect["height"] <= 0:
                return

            rel_x = screen_x - source_rect["x"]
            rel_y = screen_y - source_rect["y"]
            s_width = source_rect["width"]
            s_height = source_rect["height"]

            if not (0 <= rel_x <= s_width and 0 <= rel_y <= s_height):
                return

            target_entries = self._collect_target_entries(self.wm.get_targets(source_hwnd))
            if not target_entries:
                return

            if action_mode == "map_change":
                rel_dests = [(int(rel_x), int(rel_y)) for _ in target_entries]
            else:
                rel_dests = self.formation_engine.calculate_follower_destinations(
                    leader_x=rel_x,
                    leader_y=rel_y,
                    width=s_width,
                    height=s_height,
                    num_followers=len(target_entries),
                )

            coords = [
                self._project_point(dest_x, dest_y, s_width, s_height, t_rect)
                for (_, t_rect, _), (dest_x, dest_y) in zip(target_entries, rel_dests)
            ]

            orig_cursor = get_cursor_position()
            base_settle_s = self.switch_settle_ms / 1000.0
            base_hold_ms = self.click_hold_ms
            base_stagger_s = self.stagger_ms / 1000.0

            with high_res_timer():
                try:
                    release_all_modifiers()
                    self._dispatch_pass(
                        target_entries=target_entries,
                        coords_per_target=coords,
                        base_settle_s=base_settle_s,
                        base_hold_ms=base_hold_ms,
                        base_stagger_s=base_stagger_s,
                        is_final_pass=True,
                    )
                finally:
                    self._restore_initial_window(source.hwnd, orig_cursor, base_settle_s)
        finally:
            self._report_skipped_targets()
            self.is_replicating = False
            self._lock.release()

    def replicate_sequence(self, source_hwnd: int, sequence: Sequence[SequenceStep]) -> None:
        """Reproduit une série de clics normalisés en round-robin sur tous les suiveurs actifs."""
        lock_acquired = False
        try:
            if not sequence or not self.is_enabled:
                return
            lock_acquired = self._lock.acquire(blocking=False)
            if not lock_acquired:
                return

            self.is_replicating = True
            source = self.wm.get_account_by_hwnd(source_hwnd)
            if not source:
                return

            source_rect = source.get_rect()
            s_width = source_rect["width"] if source_rect else 0
            s_height = source_rect["height"] if source_rect else 0

            target_entries = self._collect_target_entries(self.wm.get_targets(source_hwnd))
            if not target_entries:
                return

            orig_cursor = get_cursor_position()
            base_settle_s = self.switch_settle_ms / 1000.0
            base_hold_ms = self.click_hold_ms
            base_stagger_s = self.stagger_ms / 1000.0
            last_click_idx = len(sequence) - 1
            pass_start = 0.0

            with high_res_timer():
                try:
                    release_all_modifiers()
                    for click_idx, (norm_x, norm_y, delay_s) in enumerate(sequence):
                        if self._stop_event.is_set() or not self.is_enabled:
                            break

                        if click_idx > 0 and delay_s > 0:
                            jittered_delay = max(
                                0.025,
                                delay_s * random.uniform(0.90, 1.12) + random.uniform(-0.006, 0.012),
                            )
                            remaining = jittered_delay - (time.perf_counter() - pass_start)
                            if remaining > 0 and not self._interruptible_sleep(remaining):
                                break

                        pass_start = time.perf_counter()
                        if s_width > 0 and s_height > 0:
                            rel_x = norm_x * s_width
                            rel_y = norm_y * s_height
                            coords = [
                                self._project_point(rel_x, rel_y, s_width, s_height, t_rect)
                                for _, t_rect, _ in target_entries
                            ]
                        else:
                            coords = [
                                (
                                    int(t_rect["x"] + norm_x * t_rect["width"]),
                                    int(t_rect["y"] + norm_y * t_rect["height"]),
                                )
                                for _, t_rect, _ in target_entries
                            ]

                        if not self._dispatch_pass(
                            target_entries=target_entries,
                            coords_per_target=coords,
                            base_settle_s=base_settle_s,
                            base_hold_ms=base_hold_ms,
                            base_stagger_s=base_stagger_s,
                            is_final_pass=(click_idx == last_click_idx),
                        ):
                            break
                finally:
                    self._restore_initial_window(source.hwnd, orig_cursor, base_settle_s)
        finally:
            if lock_acquired:
                self._report_skipped_targets()
                self.is_replicating = False
                self._lock.release()
            if self.on_sequence_done is not None:
                try:
                    self.on_sequence_done()
                except Exception:
                    logger.exception("Erreur dans on_sequence_done")

    def _execute_test_click(
        self,
        account: DofusAccount,
        client_ratio_x: float = 0.5,
        client_ratio_y: float = 0.5,
    ) -> bool:
        """Exécute un clic de test sous verrou sur le worker thread."""
        if not self._lock.acquire(blocking=False):
            return False
        try:
            self.is_replicating = True
            rect = account.get_rect()
            if not rect or rect["width"] <= 0 or rect["height"] <= 0:
                return False

            sx = int(rect["x"] + rect["width"] * client_ratio_x)
            sy = int(rect["y"] + rect["height"] * client_ratio_y)
            orig_cursor = get_cursor_position()

            with high_res_timer():
                try:
                    if not self._focus_target(account.hwnd, max(0.025, self.switch_settle_ms / 1000.0)):
                        logger.warning("Clic de test annulé : fenêtre de %s non activée", account.character_name)
                        return False
                    clicked = send_hardware_click(sx, sy, hold_ms=max(self.click_hold_ms, 15.0))
                    time.sleep(0.015)
                finally:
                    set_cursor_position(orig_cursor[0], orig_cursor[1])
            return clicked
        finally:
            self.is_replicating = False
            self._lock.release()
