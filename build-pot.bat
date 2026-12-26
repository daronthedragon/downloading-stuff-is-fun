@echo off
rem Optional YouTube helper (PO token provider). Needs Node. Downloads from upstream.
setlocal
cd /d "%~dp0"
rem start.bat installs the plugin with this same version, change both
set VER=1.3.1
set "SRC=bgutil-ytdlp-pot-provider-%VER%"
if not exist .venv\Scripts\python.exe (
  echo Run start.bat once first, then this.
  pause
  exit /b 1
)
where node >nul 2>nul || goto :nonode
echo Fetching bgutil-ytdlp-pot-provider %VER%...
curl -fsSL -o pot.tar.gz "https://github.com/Brainicism/bgutil-ytdlp-pot-provider/archive/refs/tags/%VER%.tar.gz" || goto :fail
if exist "%SRC%" rmdir /s /q "%SRC%"
tar xzf pot.tar.gz || goto :fail
if exist pot-provider rmdir /s /q pot-provider
if exist pot-provider (
  echo The old helper is still running - close its window, then try again.
  goto :fail
)
move "%SRC%\server" pot-provider >nul || goto :fail
rmdir /s /q "%SRC%"
del pot.tar.gz
cd pot-provider || goto :fail
call npm install --no-audit --no-fund || goto :fail
call npx tsc || goto :fail
cd ..
.venv\Scripts\python.exe -m pip install -q "bgutil-ytdlp-pot-provider==%VER%" || goto :fail
echo.
echo Done. Restart start.bat.
pause
exit /b 0
:nonode
echo Node is missing. Get it from https://nodejs.org, then try again.
pause
exit /b 1
:fail
echo Failed - the reason is above.
pause
exit /b 1
