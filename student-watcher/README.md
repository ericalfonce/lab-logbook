# Student Watcher

Runs on each student PC, reports to the server on LAN **only while checked in**.

## Setup per student PC (5 min)
1. Install Python 3: `winget install Python.Python.3.12 -e --accept-source-agreements --accept-package-agreements`
2. Copy this `student-watcher/` folder to the PC.
3. Edit `watcher-config.txt`:
   - `SERVER_URL=http://<SERVER-IP>:5000` (this PC, e.g. `http://192.168.1.208:5000`)
   - `PC_NUMBER=7` (must match the PC number the student picks at check-in)
4. Double-click `install-student.bat` (adds to Startup).
5. Reboot or run `python watcher.py` to test. It prints `Lab watcher: PC 7 -> ...`.

## How it works
- Polls `GET /api/active?computer=7` — if `free`, sleeps and logs nothing.
- If `active`, every 10s sends active app + window title, plus any new Chrome/Edge history URLs (search queries extracted server-side).
- Offline posts queue in `queue.db` and resend later.
- No keylogging, no passwords, no screenshots.

## Admin view
On server: Admin → View Session Activity, filter by PC / session / search text.
