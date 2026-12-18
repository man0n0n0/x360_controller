@echo off
rem Double-cliquer pour enregistrer une partie (ecran + manette USB).
rem Premiere fois : installe Python si besoin, puis pygame-ce et ffmpeg
rem dans un dossier .venv a cote de ce fichier. Ensuite : ouvre la fenetre.
setlocal
cd /d "%~dp0"
set VPY=.venv\Scripts\python.exe
set CHECK=import pygame._sdl2.controller, imageio_ffmpeg, serial

rem Already set up and working: open the window.
if exist "%VPY%" (
    "%VPY%" -c "%CHECK%" >nul 2>nul && goto run
    echo L'installation precedente est incomplete : on recommence.
    rmdir /s /q .venv
)

where py >nul 2>nul
if not errorlevel 1 goto make_venv

echo Python n'est pas installe : installation en cours...
winget install -e --id Python.Python.3.13 --accept-source-agreements --accept-package-agreements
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
"%VPY%" -m pip install --disable-pip-version-check -q --upgrade pip
rem pygame-ce, not pygame: it has ready-made packages for every recent
rem Python (pygame stops at 3.13 and then tries to compile, which fails).
rem --only-binary: never compile anything, fail clearly instead.
"%VPY%" -m pip install --disable-pip-version-check -q --only-binary=:all: pygame-ce imageio-ffmpeg pyserial
if errorlevel 1 goto failed
"%VPY%" -c "%CHECK%"
if errorlevel 1 goto failed

:run
title Enregistrer une partie
echo La fenetre d'enregistrement s'ouvre. Laissez ce terminal ouvert :
echo il se ferme tout seul quand on ferme la fenetre.
"%VPY%" "%~dp0record_game_gui.pyw"
if errorlevel 1 goto crashed
exit /b 0

:crashed
echo.
echo La fenetre s'est fermee sur une erreur : le detail est ci-dessus
echo et dans le fichier erreur.txt. Envoyez une capture de ce terminal.
pause
exit /b 1

:no_python
echo.
echo Impossible d'installer Python automatiquement.
echo Installez-le depuis https://www.python.org/downloads/
echo en cochant "Add python.exe to PATH", puis relancez ce fichier.
pause
exit /b 1

:failed
echo.
echo L'installation a echoue. Verifiez la connexion internet, puis relancez.
echo Si cela recommence, envoyez une capture de cette fenetre.
if exist .venv rmdir /s /q .venv
pause
exit /b 1
