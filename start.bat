@echo off
setlocal
cd /d "%~dp0" || goto :badfolder
if not exist server.py goto :badfolder

if not defined INEEDIT_PORT set "INEEDIT_PORT=7788"
rem ADDR = where this pc reaches the app. only differs when INEEDIT_HOST names one address
set "ADDR=127.0.0.1"
if defined INEEDIT_HOST if not "%INEEDIT_HOST%"=="0.0.0.0" if not "%INEEDIT_HOST%"=="localhost" set "ADDR=%INEEDIT_HOST%"
rem names the app answers to. keeps other websites from reaching it through a made-up name
if not defined INEEDIT_HOSTS (
  set "INEEDIT_HOSTS=127.0.0.1,localhost,%ADDR%"
  if "%INEEDIT_HOST%"=="0.0.0.0" echo only this pc can use the app until you list its other addresses in INEEDIT_HOSTS, see the README.
)
if not defined INEEDIT_MAX_PER_IP set "INEEDIT_MAX_PER_IP=3"
if not defined INEEDIT_MAX_QUEUE set "INEEDIT_MAX_QUEUE=200"
set /a "FIRST=%INEEDIT_PORT%" 2>nul || set "FIRST=7788"
if %FIRST% lss 1 set "FIRST=7788"
set "VPY=.venv\Scripts\python.exe"
set "STAMP=.venv\installed.txt"
set "REBUILT="

rem this copy already running? just show it. otherwise pick a free port.
call :pickport
if defined OURS goto :running
if not defined FREE goto :noport

rem can the venv's python run at all? (half-made venv, python uninstalled, too old)
if not exist "%VPY%" goto :build
"%VPY%" -c "import sys; sys.exit(sys.version_info < (3, 11))" >nul 2>nul || goto :build

rem the stamp is a copy of requirements.txt, written only after a good install
fc /b requirements.txt "%STAMP%" >nul 2>nul || goto :install
"%VPY%" -c "import sys; from importlib.util import find_spec as f; sys.exit(not all(map(f, ('yt_dlp', 'fastapi', 'uvicorn', 'curl_cffi'))))" >nul 2>nul || goto :install
goto :launch

:build
set "PY="
rem "call", because some setups have py/python as .bat files
call py -3 -c "import sys; sys.exit(sys.version_info < (3, 11))" >nul 2>nul && set "PY=py -3"
if not defined PY call python -c "import sys; sys.exit(sys.version_info < (3, 11))" >nul 2>nul && set "PY=python"
if not defined PY goto :nopython
call :venvbusy && goto :locked
if exist ".venv" (
  echo the install in .venv is broken - making a new one, this can take a few minutes...
  rmdir /s /q ".venv" 2>nul
) else (
  echo first run: setting up, this can take a few minutes...
)
if exist ".venv" goto :locked
set "REBUILT=1"
call %PY% -m venv .venv || goto :venvfail

:install
if not defined REBUILT echo checking what needs installing...
call :venvbusy && goto :locked
if exist "%STAMP%" del "%STAMP%"
"%VPY%" -m pip --version >nul 2>nul || goto :broken
"%VPY%" -m pip install -q --disable-pip-version-check -r requirements.txt || goto :pipfail
rem the youtube helper has its own plugin; a new venv needs it again (same version as in build-pot.bat)
if exist pot-provider\build\main.js "%VPY%" -m pip install -q --disable-pip-version-check bgutil-ytdlp-pot-provider==1.3.1
"%VPY%" -c "import yt_dlp, fastapi, uvicorn, curl_cffi" || goto :broken
copy /y requirements.txt "%STAMP%" >nul
echo setup done.
goto :launch

:broken
rem packages are damaged. start over once, then give up.
if not defined REBUILT goto :build
goto :pipfail

:pipfail
rem offline with an older but working install: still usable
"%VPY%" -c "import yt_dlp, fastapi, uvicorn" >nul 2>nul || goto :installfail
echo.
echo couldn't install the newest parts - starting with what's there. will retry next time.
echo.

:launch
rem look again: setup can take minutes, and the port may be gone by now
call :pickport
if defined OURS goto :running
if not defined FREE goto :noport
if not "%FREE%"=="%FIRST%" (
  echo.
  echo port %FIRST% is taken by another program, or by another or older copy of this app.
  echo it was left alone. this copy runs here instead: http://%ADDR%:%FREE%
  if "%FIRST%"=="7788" echo the browser extension only knows port 7788, so it keeps talking to the other one.
  echo to use port %FIRST% here, close the other one, then this window, and run start.bat again.
  echo.
)
set "INEEDIT_PORT=%FREE%"
set "URL=http://%ADDR%:%FREE%"
where ffmpeg >nul 2>nul || (
  echo.
  echo ffmpeg is missing - mp3s and most videos won't work without it. to get it, run:
  echo   winget install Gyan.FFmpeg
  echo then close this window and run start.bat again.
  echo.
)
rem PO token helper - YouTube needs it more and more. Skipped if not built or already up.
if exist pot-provider\build\main.js (
  curl -s --noproxy "*" --connect-timeout 0.5 -m 3 -o nul http://127.0.0.1:4416/ping 2>nul || (
    start "ineedit-pot" /min cmd /c "cd pot-provider && node build/main.js"
  )
)
rem waits in the background, opens the page once the server answers
if not defined INEEDIT_NO_BROWSER start "" /b cmd /c "curl -s --noproxy * --connect-timeout 0.5 --retry 90 --retry-delay 1 --retry-connrefused %URL%/api/health 2>nul | findstr ytdlp >nul && start %URL%"
rem remember which code this port is running, so a later start can tell if it's outdated
copy /b /y server.py+soundcloud.py ".venv\started-%FREE%.txt" >nul
"%VPY%" server.py
if not errorlevel 1 exit /b 0
echo.
rem packages gone bad since the last check? then the next start reinstalls them
"%VPY%" -c "import yt_dlp, fastapi, uvicorn, curl_cffi" >nul 2>nul || goto :damaged
echo the app stopped. if you didn't close it, the reason is above.
echo if it's about port %INEEDIT_PORT%, pick another one:
echo   set INEEDIT_PORT=7799
echo in a terminal, then run start.bat from there.
pause
exit /b 1

:running
set "URL=http://%ADDR%:%OURS%"
echo already running: %URL%
if not "%OURS%"=="7788" echo the browser extension only knows port 7788, so it can't reach this copy.
if not defined INEEDIT_NO_BROWSER start "" "%URL%"
exit /b 0

:damaged
if exist "%STAMP%" del "%STAMP%"
if defined REBUILT goto :installfail
echo some installed parts are damaged - repairing...
goto :build

:nopython
echo this needs python 3.11 or newer, and none was found. to get it, run:
echo   winget install Python.Python.3.12
echo then close this window and run start.bat again.
goto :fail

:locked
echo couldn't replace the .venv folder - something is still using it.
echo close any other window of this app, then run start.bat again.
goto :fail

:noport
echo ports %FIRST% to %LAST% are all taken. pick another one:
echo   set INEEDIT_PORT=9000
echo in a terminal, then run start.bat from there.
goto :fail

:venvfail
echo python couldn't set up the .venv folder. is the disk full, or the folder read-only?
goto :fail

:installfail
echo.
echo setup didn't finish. check your internet connection, then run start.bat again.
goto :fail

:badfolder
echo can't find the app's files. unzip the whole folder somewhere on this pc and
echo run start.bat from there.

:fail
pause
exit /b 1

rem ---- helpers ----

:pickport
rem OURS = port where this same copy already answers, FREE = first unused port
set "OURS="
set "FREE="
set "PORT=%FIRST%"
set /a "LAST=FIRST+9"
rem a running server hands out what's in our web folder only if it runs from this folder
set "PROBE=check-%RANDOM%%RANDOM%.txt"
set "TOKEN=%RANDOM%-%RANDOM%-%RANDOM%"
>"web\%PROBE%" echo %TOKEN%
:nextport
rem listening ports have 0 as the other side's port. the word LISTENING gets translated, this doesn't.
netstat -an -p tcp | findstr /r /c:":%PORT%  *0\.0\.0\.0:0 " >nul
if errorlevel 1 (
  if not defined FREE set "FREE=%PORT%"
  goto :portdone
)
curl -s --noproxy "*" --connect-timeout 0.5 -m 3 "http://%ADDR%:%PORT%/%PROBE%" 2>nul | findstr /c:"%TOKEN%" >nul || goto :portdone
rem same folder. same code too?
copy /b /y server.py+soundcloud.py ".venv\now.txt" >nul 2>nul
fc /b ".venv\now.txt" ".venv\started-%PORT%.txt" >nul 2>nul && set "OURS=%PORT%"
:portdone
set /a PORT+=1
if not defined OURS if %PORT% leq %LAST% goto :nextport
del "web\%PROBE%" 2>nul
exit /b 0

:venvbusy
rem windows won't open a running program for writing. success means: in use.
if not exist "%VPY%" exit /b 1
rem a program that just closed can hold on a moment longer, so ask a few times
for /l %%N in (1,1,4) do (
  2>nul ( >>"%VPY%" (call ) ) && exit /b 1
  ping -n 2 127.0.0.1 >nul
)
exit /b 0
