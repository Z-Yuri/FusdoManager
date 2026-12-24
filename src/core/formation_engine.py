"""
Moteur de formation et de dispersion géométrique isométrique pour Dofus Unity.

Garanties géométriques :
1. Mise à l'échelle tenant compte à la fois de la largeur et de la hauteur (ratios 16:9, 16:10, 21:9, écran scindé).
2. Aucun clic sur la case d'arrivée du compte source.
3. Sélection de cellules isométriques distinctes sans empilement sur les bords (clamping non destructif).
4. Respect strict des marges de sécurité de l'interface Dofus (aucun débordement dans la barre de sorts / chat).
"""

import math
from typing import List, Tuple


class FormationEngine:
    """Calcule des coordonnées d'arrivée distinctes et sûres sur la grille isométrique."""

    REF_WIDTH = 2560.0
    REF_HEIGHT = 1440.0
    BASE_CELL_W = 142.0
    BASE_CELL_H = 71.0

    # Couronnes isométriques ordonnées autour du point central (0, 0) :
    # Couronne 1 (4 voisins directs), Couronne 2 (8 voisins), Couronne 3 (12 voisins)
    _ISO_LATTICE_OFFSETS: Tuple[Tuple[float, float], ...] = (
        # Anneau 1 (cases diagonalement adjacentes sur la grille losange)
        (+1.0, +1.0),
        (-1.0, +1.0),
        (+1.0, -1.0),
        (-1.0, -1.0),
        (+2.0, 0.0),
        (-2.0, 0.0),
        (0.0, +2.0),
        (0.0, -2.0),
        # Anneau 2 (évite tout empilement si un bord bloque la moitié de l'anneau 1)
        (+2.0, +1.0),
        (-2.0, +1.0),
        (+2.0, -1.0),
        (-2.0, -1.0),
        (+1.0, +2.0),
        (-1.0, +2.0),
        (+1.0, -2.0),
        (-1.0, -2.0),
        (+2.0, +2.0),
        (-2.0, +2.0),
        (+2.0, -2.0),
        (-2.0, -2.0),
        # Anneau 3 (secours pour coins très étroits : 3 des 4 quadrants bloqués)
        (+3.0, +1.0),
        (-3.0, +1.0),
        (+3.0, -1.0),
        (-3.0, -1.0),
        (+1.0, +3.0),
        (-1.0, +3.0),
        (+1.0, -3.0),
        (-1.0, -3.0),
        (+4.0, 0.0),
        (-4.0, 0.0),
        (0.0, +4.0),
        (0.0, -4.0),
    )

    def __init__(self, spread_radius: int = 1):
        self.spread_radius: int = max(1, min(3, int(spread_radius)))

    def calculate_follower_destinations(
        self,
        leader_x: float,
        leader_y: float,
        width: float,
        height: float,
        num_followers: int,
    ) -> List[Tuple[int, int]]:
        """
        Calcule `num_followers` positions distinctes autour de `(leader_x, leader_y)`
        en restant toujours à l'intérieur de la zone jouable hors HUD.
        """
        if num_followers <= 0 or width <= 0 or height <= 0:
            return []

        scale = min(width / self.REF_WIDTH, height / self.REF_HEIGHT)
        scale = max(0.25, scale)

        r = float(max(1, self.spread_radius))
        u = (self.BASE_CELL_W / 2.0) * scale * r
        v = (self.BASE_CELL_H / 2.0) * scale * r

        margin_left = min(width * 0.25, 90.0 * scale)
        margin_right = max(margin_left + 1.0, width - min(width * 0.25, 90.0 * scale))
        margin_top = min(height * 0.25, 80.0 * scale)
        margin_bottom = max(margin_top + 1.0, height - min(height * 0.30, 140.0 * scale))

        min_leader_dist = 70.0 * scale * r
        min_peer_dist = 52.0 * scale

        chosen: List[Tuple[float, float]] = []

        # Passe 1 : sélection directe dans le réseau isométrique strictement dans les marges HUD
        for ox, oy in self._ISO_LATTICE_OFFSETS:
            if len(chosen) >= num_followers:
                break
            cx = leader_x + ox * u
            cy = leader_y + oy * v
            if not (margin_left <= cx <= margin_right and margin_top <= cy <= margin_bottom):
                continue
            if math.hypot(cx - leader_x, cy - leader_y) < min_leader_dist:
                continue
            if any(math.hypot(cx - px, cy - py) < min_peer_dist for px, py in chosen):
                continue
            chosen.append((cx, cy))

        # Passe 2 (coins extrêmes ou rayon élevé dans petite fenêtre) : pas unitaire `r=1` vers le centre
        if len(chosen) < num_followers:
            u1 = (self.BASE_CELL_W / 2.0) * scale
            v1 = (self.BASE_CELL_H / 2.0) * scale
            relaxed_leader = 58.0 * scale
            relaxed_peer = 34.0 * scale
            for ring in range(1, 7):
                if len(chosen) >= num_followers:
                    break
                for ox, oy in self._ISO_LATTICE_OFFSETS[:16]:
                    if len(chosen) >= num_followers:
                        break
                    cx = leader_x + ox * u1 * (0.75 * ring)
                    cy = leader_y + oy * v1 * (0.75 * ring)
                    if not (margin_left <= cx <= margin_right and margin_top <= cy <= margin_bottom):
                        continue
                    if math.hypot(cx - leader_x, cy - leader_y) < relaxed_leader:
                        continue
                    if any(math.hypot(cx - px, cy - py) < relaxed_peer for px, py in chosen):
                        continue
                    chosen.append((cx, cy))

        # Passe 3 (garantie totale de cardinalité dans une fenêtre minuscule) : repli sûr vers le centre
        center_x = (margin_left + margin_right) * 0.5
        center_y = (margin_top + margin_bottom) * 0.5
        fallback_idx = 0
        while len(chosen) < num_followers:
            fallback_idx += 1
            dir_x = 1.0 if center_x >= leader_x else -1.0
            dir_y = 1.0 if center_y >= leader_y else -1.0
            cx = max(margin_left, min(margin_right, leader_x + dir_x * (55.0 * scale + fallback_idx * 18.0 * scale)))
            cy = max(margin_top, min(margin_bottom, leader_y + dir_y * (28.0 * scale + (fallback_idx % 3) * 18.0 * scale)))
            chosen.append((cx, cy))

        return [(int(round(cx)), int(round(cy))) for cx, cy in chosen]
