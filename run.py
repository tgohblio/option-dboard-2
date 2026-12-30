"""Launch OTP Tracker with the view chosen in Settings.

Usage:
    python run.py                     # honors data/settings.json (desktop or browser)
    OTP_TRACKER_PORT=8550 python run.py

Unlike ``flet run``, this launcher reads the preference instead of forcing a
view, so Settings → Run in browser view takes effect on the next start.
"""

from __future__ import annotations

import runpy
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "src"))


if __name__ == "__main__":
    # Execute the real entry point so ``main.py`` owns the app target and the
    # setting-aware launch logic (rather than duplicating it here).
    runpy.run_path(str(ROOT / "src" / "main.py"), run_name="__main__")