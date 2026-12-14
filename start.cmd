@echo off
setlocal
cd /d "%~dp0"
chcp 65001 >nul
rem Local settings (data folder, public mode) live in start.local.cmd, which is not committed.
if exist "%~dp0start.local.cmd" call "%~dp0start.local.cmd"
python -c "import sys; raise SystemExit(sys.version_info < (3, 11))" >nul 2>nul
if errorlevel 1 goto launcher
set "bot_python=python"
goto dependencies

:launcher
py -3 -c "import sys; raise SystemExit(sys.version_info < (3, 11))" >nul 2>nul
if errorlevel 1 goto missing
set "bot_python=py -3"

:dependencies
%bot_python% -c "import PIL, webview, playwright" >nul 2>nul
if not errorlevel 1 goto start
%bot_python% -m pip install -r requirements.txt
if errorlevel 1 goto finished

:start
%bot_python% bot.py %*
goto finished

:missing
echo Python 3.11 or newer is required. https://www.python.org/downloads/
cmd /c exit 1

:finished
set "result=%errorlevel%"
if not "%result%"=="0" pause
exit /b %result%
