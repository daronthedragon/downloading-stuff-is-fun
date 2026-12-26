@echo off
setlocal
cd /d "%~dp0" || goto :missing
set "VPY=.venv\Scripts\python.exe"
set "STAMP=.venv\installed.txt"

if not exist "%VPY%" goto :missing
"%VPY%" -m pip --version >nul 2>nul || goto :missing

rem windows can't replace files the app has open
rem (nor open a running program for writing, which is how we can tell. other copies don't matter)
2>nul ( >>"%VPY%" (call ) ) || goto :running

echo updating...
rem no stamp until it worked, so start.bat repairs a half-finished update
if exist "%STAMP%" del "%STAMP%"
"%VPY%" -m pip install -q --disable-pip-version-check --upgrade --upgrade-strategy eager -r requirements.txt || goto :fail
"%VPY%" -c "import yt_dlp, fastapi, uvicorn, curl_cffi; print('up to date: yt-dlp', yt_dlp.version.__version__)" || goto :fail
copy /y requirements.txt "%STAMP%" >nul
pause
exit /b 0

:running
echo the app is running. close its window first, then run update.bat again.
pause
exit /b 1

:missing
echo the app isn't set up yet, so there's nothing to update. run start.bat - it installs
echo the newest version of everything.
pause
exit /b 1

:fail
echo.
echo the update did NOT finish - the reason is above. check your internet connection and
echo try again. start.bat repairs anything left half done.
pause
exit /b 1
