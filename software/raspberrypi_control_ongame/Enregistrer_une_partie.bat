@echo off
rem Double-cliquer pour enregistrer une partie (ecran + manette USB).
rem Premiere fois : installe Python si besoin, puis pygame et ffmpeg
rem dans un dossier .venv a cote de ce fichier. Ensuite : ouvre la fenetre.
setlocal
cd /d "%~dp0"

if exist ".venv\Scripts\pythonw.exe" goto run

where py >nul 2>nul
if not errorlevel 1 goto make_venv

echo Python n'est pas installe : installation en cours...
winget install -e --id Python.Python.3.12 --accept-source-agreements --accept-package-agreements
if errorlevel 1 goto no_python
echo.
echo Python est installe. Fermez cette fenetre et double-cliquez a nouveau
echo sur Enregistrer_une_partie.bat.
pause
exit /b 0

:make_venv
echo Premiere utilisation : preparation, environ une minute...
py -3 -m venv .venv
if errorlevel 1 goto failed
".venv\Scripts\python.exe" -m pip install --disable-pip-version-check -q --upgrade pip
".venv\Scripts\python.exe" -m pip install --disable-pip-version-check -q imageio-ffmpeg
if errorlevel 1 goto failed
rem pygame-ce publishes wheels for newer Pythons sooner than pygame.
".venv\Scripts\python.exe" -m pip install --disable-pip-version-check -q pygame
if errorlevel 1 ".venv\Scripts\python.exe" -m pip install --disable-pip-version-check -q pygame-ce
if errorlevel 1 goto failed

:run
start "" ".venv\Scripts\pythonw.exe" "%~dp0record_game_gui.pyw"
exit /b 0

:no_python
echo.
echo Impossible d'installer Python automatiquement.
echo Installez-le depuis https://www.python.org/downloads/
echo en cochant "Add python.exe to PATH", puis relancez ce fichier.
pause
exit /b 1

:failed
echo.
echo L'installation a echoue : verifiez la connexion internet, puis relancez.
if exist .venv rmdir /s /q .venv
pause
exit /b 1
