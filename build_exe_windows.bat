@echo off
setlocal enabledelayedexpansion

REM ==============================================
REM Build FinancialLearningConsole.exe (Windows)
REM ==============================================
REM Output:
REM   dist\FinancialLearningConsole\FinancialLearningConsole.exe
REM
REM Notes:
REM - Uses a dedicated venv (.venv) in the project folder.
REM - Builds using the spec file (desktop_app\FinancialLearningConsole.spec)
REM - Default mode stores DB/artifacts/labels under the user's data directory.
REM   Portable mode: create an empty file named PORTABLE_MODE next to the exe.

cd /d %~dp0

if exist .venv (
  echo [INFO] Using existing venv: .venv
) else (
  echo [INFO] Creating venv: .venv
  py -m venv .venv
  if errorlevel 1 (
    echo [ERROR] Failed to create venv. Make sure Python is installed and 'py' works.
    exit /b 1
  )
)

call .venv\Scripts\activate
if errorlevel 1 (
  echo [ERROR] Failed to activate venv.
  exit /b 1
)

python -m pip install --upgrade pip
if errorlevel 1 exit /b 1

echo [INFO] Installing requirements...
pip install -r requirements_desktop_full.txt
if errorlevel 1 (
  echo [ERROR] pip install failed.
  exit /b 1
)

echo [INFO] Cleaning previous build outputs...
if exist build rmdir /s /q build
if exist dist rmdir /s /q dist

echo [INFO] Running PyInstaller...
pyinstaller "%~dp0desktop_app\FinancialLearningConsole.spec" --noconfirm
if errorlevel 1 (
  echo [ERROR] PyInstaller build failed.
  exit /b 1
)

echo.
echo [OK] Build complete.
echo      EXE: dist\FinancialLearningConsole\FinancialLearningConsole.exe

echo.
echo To run in portable mode:
echo   cd dist\FinancialLearningConsole
echo   type NUL ^> PORTABLE_MODE
echo   FinancialLearningConsole.exe

endlocal
