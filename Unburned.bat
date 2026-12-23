@echo off
rem Double click to open The Unburned. It needs Python 3.9 to 3.13 (https://www.python.org/downloads/).
cd /d "%~dp0"
title Unburned
set "PY="
where py >nul 2>nul && set "PY=py -3"
if not defined PY where python >nul 2>nul && set "PY=python"
if not defined PY (
  echo.
  echo  Python 3 was not found.
  echo  Install it from https://www.python.org/downloads/ and check "Add python.exe to PATH".
  echo.
  pause
  exit /b 1
)
%PY% -c "import libtorrent, coincurve, websockets, certifi" >nul 2>nul && goto run
rem libtorrent takes a while to support each new Python: use another installed version if it already works there
for %%V in (3.13 3.12 3.11 3.10 3.9) do py -%%V -c "import libtorrent, coincurve, websockets, certifi" >nul 2>nul && (set "PY=py -%%V" & goto run)
echo Installing dependencies (first run only)...
%PY% -m pip install --user -q --only-binary=:all: libtorrent coincurve websockets certifi >nul 2>nul
%PY% -c "import libtorrent, coincurve, websockets, certifi" >nul 2>nul && goto run
for %%V in (3.13 3.12 3.11 3.10 3.9) do py -%%V -m pip install --user -q --only-binary=:all: libtorrent coincurve websockets certifi >nul 2>nul && (set "PY=py -%%V" & goto run)
echo.
echo  Could not install libtorrent, coincurve, websockets and certifi. They are ready for Python 3.9 to 3.13: install one of those and open this again,
echo  or use Unburned.exe, which needs nothing else. Opening without it: downloading will need qBittorrent.
echo.
:run
rem certifi: the list of web certificates, for Windows that do not have our root yet
%PY% -c "import certifi" >nul 2>nul || %PY% -m pip install --user -q certifi >nul 2>nul
%PY% unburned.py %*
if errorlevel 1 pause
