@echo off
cd /d "%~dp0"
echo Installing dependencies (first run only)...
python -m pip install -r requirements.txt --quiet
if not defined LAB_PORT set "LAB_PORT=5000"
if not defined LAB_HOST set "LAB_HOST=0.0.0.0"
echo Starting Lab Logbook for this computer and the laboratory network.
echo Local address: http://localhost:%LAB_PORT%
echo Other computers: http://SERVER-IP:%LAB_PORT%
start "" http://localhost:%LAB_PORT%
python app.py
pause
