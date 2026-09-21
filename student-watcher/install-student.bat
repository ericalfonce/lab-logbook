@echo off
REM Install Lab Watcher on a STUDENT PC - run once.
REM 1. Copy this whole student-watcher folder to the student PC
REM 2. Edit watcher-config.txt (SERVER_URL + PC_NUMBER)
REM 3. Double-click this file.
set DST=%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup
copy "%~dp0watcher.py" "%DST%\lab-watcher.py" /Y
copy "%~dp0watcher-config.txt" "%DST%\watcher-config.txt" /Y
(
echo @echo off
echo cd /d "%DST%"
echo python "%DST%\lab-watcher.py"
echo pause
) > "%DST%\Lab-Watcher.bat"
echo Installed. Reboot to start watcher, or run: python "%DST%\lab-watcher.py"
echo Needs Python 3 on student PC: winget install Python.Python.3.12 -e --accept-source-agreements --accept-package-agreements
pause
