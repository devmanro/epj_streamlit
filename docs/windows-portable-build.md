# Windows portable build (team trial)

This is a **one-folder** Windows build, not a single-file/self-extracting EXE. It launches Streamlit on `127.0.0.1` and opens the user's default browser. The first run creates/uses `data/app_local.db` next to `EPJStreamlit.exe` (the configured default); no seed database is copied.

## Build (on Windows 10/11 x64)

1. Install **64-bit Python 3.11** and ensure the Python Launcher (`py`) is available.
2. Check out/copy the project to a Windows build machine. From the project root, run:

   ```bat
   scripts\build_windows_portable.bat
   ```

3. When it completes, distribute the **entire** `dist\windows\EPJStreamlit\` directory. Users should extract it somewhere writable, such as a folder under Documents, and run `EPJStreamlit.exe`. Do not distribute only the EXE.

The script creates an isolated `.venv-winbuild`, installs `requirements.txt`, then runs PyInstaller. Generated files are under `build/` and `dist/`; neither should be committed. The folder build intentionally disables UPX compression and does not use one-file mode or obfuscation.

## User data and API credentials

- SQLite data lives at `dist\windows\EPJStreamlit\data\app_local.db`. Back up that file before replacing/updating the portable folder. For a team trial, give each person their own extracted copy; do not put this SQLite file on a shared network drive.
- WhatsApp and external API features need internet access. API credentials can be provided as environment variables (`ID_INSTANCE`, `API_TOKEN`, `WAHERO_API_KEY`) or in a local `.streamlit\secrets.toml`. Do not include real credentials in a distributed build or commit secrets to Git. The bundled app cannot make embedded credentials secret.
- Local execution still uses the development login code in `main.py`; replace its demo credentials and authentication approach before relying on it for team security.

## Validation before sharing

Test the output on a clean Windows 10/11 x64 PC without Python installed. Confirm first launch, browser opening, database persistence after restart, core workflows, file exports, and WhatsApp/API behavior. Test with the actual team's endpoint/security policies. Antivirus results depend on each vendor and the reputation of the build; this workflow cannot guarantee a clean verdict. If detection occurs, submit the file to the vendor for review rather than attempting to evade detection. Code signing can help establish publisher identity later, but does not guarantee a no-warning result.
