"""
Point d'entrée principal pour Fusdo Manager.
"""

import os
import sys

CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
PARENT_DIR = os.path.dirname(CURRENT_DIR)
if PARENT_DIR not in sys.path:
    sys.path.insert(0, PARENT_DIR)

from src.core.click_engine import ClickEngine
from src.core.window_manager import WindowManager
from src.gui.app import FusdoApp
from src.utils.config import ConfigManager
from src.utils.logger import get_logger, setup_logging


def main() -> None:
    setup_logging()
    logger = get_logger("main")

    try:
        config_mgr = ConfigManager()
        window_mgr = WindowManager()
        click_engine = ClickEngine(window_manager=window_mgr)

        app = FusdoApp(
            wm=window_mgr,
            engine=click_engine,
            config_mgr=config_mgr,
        )
        app.mainloop()
    except Exception:
        logger.exception("Erreur fatale dans Fusdo Manager")
        raise


if __name__ == "__main__":
    main()
