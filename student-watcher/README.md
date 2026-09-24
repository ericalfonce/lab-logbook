# Student Watcher

Runs on each student PC, reports to the server on LAN **only while checked in**.

## Setup per student PC (one double-click)
1. Copy this `student-watcher/` folder to the PC (USB).
2. Double-click **`setup-student.bat`** (run once). It does everything:
   - installs Python 3.12 via winget if missing (see `requirements-student.txt`)
   - asks for this PC's number, writes `watcher-config.txt`
   - installs watcher to `%LOCALAPPDATA%\LabWatcher`
   - adds silent autostart (`Lab-Watcher.vbs` in Startup — runs hidden every login)
   - starts the watcher now + opens `http://ICT:5000/` to verify reachability
3. Reboot test: after login, no window appears (silent) — confirm on server
   Admin → View Session Activity after a test check-in.
   Manual check on student PC: Task Manager → `pythonw.exe` running.

Legacy: `install-student.bat` (visible console mode) still included if you prefer it.

## How it works
- Polls `GET /api/active?computer=7` — if `free`, sleeps and logs nothing (history cursors still advance, so free-period browsing never replays later).
- Hostnames resolve to IPv4 first (no dead-IPv6 stalls) and re-resolve every cycle — survives server DHCP IP changes; IP fallback tried automatically.
- Single instance: a second copy exits immediately (lockfile). All errors go to `watcher.log` (rotated) — nothing dies silently.
- **Self-update:** checks the server's `watcher.py` hash every ~2 minutes; when you change it on the server, PCs download, verify, replace, and restart on their own — no more walking to 30 PCs. Set `AUTO_UPDATE=0` to disable. (PCs set up before self-update existed need one manual re-copy to bootstrap.)
- If `active`, every 10s sends active app + window title, plus any new Chrome/Edge history URLs (search queries extracted server-side).
- **Social block (only while checked in):** any new history URL matching `BLOCKED_DOMAINS` is logged as `BLOCKED` (red row in Admin → Session Activity), a warning pops up, and the browser is closed. `setup-student.bat` (run once as Admin) additionally hard-blocks the domains in the hosts file so they stay unreachable even with the watcher off.
- Offline posts queue in `queue.db` and resend later.
- No keylogging, no passwords, no screenshots.

## Admin view
On server: Admin → View Session Activity, filter by PC / session / search text.
