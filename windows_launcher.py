"""Launch the bundled Streamlit app from a PyInstaller one-folder build."""
from __future__ import annotations

import os
import sys
from pathlib import Path


def main() -> int:
    # PyInstaller places bundled resources in _MEIPASS. Keep app code there,
    # but keep mutable app state (SQLite, reports, uploads) beside the EXE.
    bundle_root = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    app_root = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent

    os.environ["APP_ROOT"] = str(app_root)
    os.environ.setdefault("DB_TARGET", "local")
    os.environ.setdefault("STREAMLIT_BROWSER_GATHER_USAGE_STATS", "false")
    # Run with the portable folder as CWD: relative assets, reports, uploads,
    # and Streamlit's optional .streamlit/secrets.toml then resolve there.
    os.chdir(app_root)
    sys.path.insert(0, str(bundle_root))

    app_script = bundle_root / "main.py"
    if not app_script.is_file():
        raise FileNotFoundError(f"Bundled Streamlit entry point not found: {app_script}")

    # Streamlit uses headless=false to open the local app in the default browser.
    sys.argv = [
        "streamlit", "run", str(app_script),
        "--global.developmentMode=false",
        "--server.address=127.0.0.1",
        "--server.headless=false",
        "--server.port=8501",
        "--browser.gatherUsageStats=false",
    ]
    from streamlit.web.cli import main as streamlit_main
    return int(streamlit_main() or 0)


if __name__ == "__main__":
    raise SystemExit(main())
