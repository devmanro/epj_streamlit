@echo off
setlocal
cd /d "%~dp0\.."

where py >nul 2>nul
if errorlevel 1 (
  echo ERROR: Python Launcher for Windows was not found. Install Python 3.11 x64 first.
  exit /b 1
)

py -3.11 -c "import struct,sys; assert struct.calcsize('P') == 8; print(sys.version)" >nul 2>nul
if errorlevel 1 (
  echo ERROR: Python 3.11 64-bit is required to build this Windows package.
  exit /b 1
)

if not exist ".venv-winbuild\Scripts\python.exe" (
  echo Creating isolated Windows build environment...
  py -3.11 -m venv .venv-winbuild
  if errorlevel 1 exit /b 1
)

call ".venv-winbuild\Scripts\activate.bat"
python -m pip install --upgrade pip
if errorlevel 1 exit /b 1
python -m pip install -r requirements.txt
if errorlevel 1 exit /b 1

REM PyInstaller builds a portable folder, not a self-extracting one-file EXE.
python -m PyInstaller --noconfirm --clean --distpath "dist\windows" --workpath "build\pyinstaller-windows" windows_portable.spec
if errorlevel 1 exit /b 1

if not exist "dist\windows\EPJStreamlit\data" mkdir "dist\windows\EPJStreamlit\data"
if errorlevel 1 exit /b 1
REM Assets are beside the EXE so existing relative asset paths continue to work.
xcopy "assets" "dist\windows\EPJStreamlit\assets" /E /I /Y >nul
if errorlevel 1 exit /b 1

echo.
echo Build complete: dist\windows\EPJStreamlit\
echo Run EPJStreamlit.exe from that folder. The app uses data\app_local.db beside the executable.
echo Keep the full folder together and extract it somewhere the user can write, such as Documents.
endlocal
