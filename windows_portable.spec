# PyInstaller one-folder build. Run from the repository root on Windows.
from pathlib import Path
from PyInstaller.utils.hooks import collect_all, collect_submodules
from PyInstaller.building.datastruct import Tree

ROOT = Path(SPECPATH).resolve()
datas = []
binaries = []
hiddenimports = []

# Streamlit loads application scripts at runtime, so PyInstaller cannot see all
# app imports from the launcher. Collect app source folders as files and include
# the major dynamically-loaded libraries and their package data explicitly.
for folder in ("assets", "domain", "infrastructure", "modules", "tools"):
    path = ROOT / folder
    if path.exists():
        datas += Tree(str(path), prefix=folder)

for filename in ("main.py", "showmain.py"):
    datas.append((str(ROOT / filename), "."))

config_dir = ROOT / ".streamlit"
if config_dir.exists():
    datas += Tree(str(config_dir), prefix=".streamlit")

packages = [
    "streamlit", "streamlit_aggrid", "streamlit_drawable_canvas",
    "pandas", "numpy", "pyarrow", "altair", "plotly", "matplotlib",
    "fitz", "docx", "sqlalchemy", "PIL", "openpyxl", "requests",
    "dotenv", "psycopg2",
]
for package in packages:
    try:
        package_datas, package_binaries, package_hiddenimports = collect_all(package)
    except Exception as exc:
        print(f"Skipping unavailable optional package {package}: {exc}")
        continue
    datas += package_datas
    binaries += package_binaries
    hiddenimports += package_hiddenimports

# Keep all app modules importable when Streamlit executes main.py dynamically.
for package in ("domain", "infrastructure", "modules", "tools", "assets"):
    try:
        hiddenimports += collect_submodules(package)
    except Exception:
        pass

# Exclude test/build-only modules that are in requirements.txt but not used by
# the app runtime. Playwright's browser binaries are deliberately not bundled.
excludes = ["pytest", "pytest_playwright", "playwright", "IPython", "jupyter"]

a = Analysis(
    [str(ROOT / "windows_launcher.py")],
    pathex=[str(ROOT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="EPJStreamlit",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    disable_windowed_traceback=False,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="EPJStreamlit",
)
