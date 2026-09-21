"""
Lab Logbook - Student PC Watcher (Windows, stdlib only).
Tracks active app/window + Chrome/Edge URLs ONLY while checked in,
and POSTs to the central server on LAN.

Config (watcher-config.txt next to this file, KEY=VALUE lines):
  SERVER_URL=http://192.168.1.208:5000
  PC_NUMBER=7
  ACTIVE_POLL=15      seconds between /api/active checks when free
  SEND_INTERVAL=10    seconds between activity posts when active

Run on student login via install-student.bat (Startup folder).
No keylogging, no passwords, no screen capture.
"""
import ctypes
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
import urllib.request
import urllib.error
from datetime import datetime

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "watcher-config.txt")
QUEUE_DB = os.path.join(BASE_DIR, "queue.db")

DEFAULTS = {
    "SERVER_URL": "http://192.168.1.208:5000",
    "PC_NUMBER": "1",
    "ACTIVE_POLL": "15",
    "SEND_INTERVAL": "10",
}


def load_config():
    cfg = dict(DEFAULTS)
    if os.path.exists(CONFIG_PATH):
        with open(CONFIG_PATH, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                cfg[k.strip()] = v.strip()
    for k in ("SERVER_URL", "PC_NUMBER"):
        env = os.environ.get("LAB_" + k)
        if env:
            cfg[k] = env
    cfg["SERVER_URL"] = cfg["SERVER_URL"].rstrip("/")
    return cfg


# ---------- active window (ctypes, no deps) ----------
user32 = ctypes.windll.user32 if os.name == "nt" else None
kernel32 = ctypes.windll.kernel32 if os.name == "nt" else None
psapi = ctypes.windll.psapi if os.name == "nt" else None


def get_active_window():
    """Return (app_name, window_title). Best effort, never raises."""
    if not user32:
        return ("", "")
    try:
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return ("", "")
        length = user32.GetWindowTextLengthW(hwnd)
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        title = buf.value or ""
        app = ""
        try:
            pid = ctypes.c_ulong()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            h = kernel32.OpenProcess(0x0400 | 0x0010, False, pid.value)
            if h:
                name_buf = ctypes.create_unicode_buffer(260)
                if psapi.GetModuleBaseNameW(h, None, name_buf, 260):
                    app = name_buf.value or ""
                kernel32.CloseHandle(h)
        except Exception:
            pass
        return (app, title)
    except Exception:
        return ("", "")


# ---------- browser history ----------
def history_paths():
    local = os.environ.get("LOCALAPPDATA", "")
    candidates = [
        os.path.join(local, r"Google\Chrome\User Data\Default\History"),
        os.path.join(local, r"Microsoft\Edge\User Data\Default\History"),
    ]
    return [p for p in candidates if os.path.exists(p)]


def read_new_urls(since_chrome_time):
    """Return (rows, max_time). rows = [(url, title, chrome_time)]."""
    newest = since_chrome_time
    out = []
    for src in history_paths():
        try:
            tmp = os.path.join(tempfile.gettempdir(), "lab_hist_%d.db" % os.getpid())
            shutil.copyfile(src, tmp)
            con = sqlite3.connect(tmp)
            cur = con.execute(
                "SELECT url, title, last_visit_time FROM urls "
                "WHERE last_visit_time > ? ORDER BY last_visit_time ASC LIMIT 50",
                (since_chrome_time,),
            )
            for url, title, t in cur.fetchall():
                out.append((url or "", title or "", t or 0))
                if t and t > newest:
                    newest = t
            con.close()
            try:
                os.remove(tmp)
            except OSError:
                pass
        except Exception:
            continue
    out.sort(key=lambda r: r[2])
    return out, newest


# ---------- http helpers (urllib, stdlib) ----------
def http_get(url, timeout=8):
    req = urllib.request.Request(url, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def http_post(url, payload, timeout=8):
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8") or "{}")


# ---------- offline queue ----------
def queue_init():
    con = sqlite3.connect(QUEUE_DB)
    con.execute("CREATE TABLE IF NOT EXISTS queue (id INTEGER PRIMARY KEY, payload TEXT)")
    con.commit()
    con.close()


def queue_add(payload):
    con = sqlite3.connect(QUEUE_DB)
    con.execute("INSERT INTO queue (payload) VALUES (?)", (json.dumps(payload),))
    con.commit()
    con.close()


def queue_flush(server):
    con = sqlite3.connect(QUEUE_DB)
    rows = con.execute("SELECT id, payload FROM queue ORDER BY id LIMIT 50").fetchall()
    ok_ids = []
    for rid, payload in rows:
        try:
            http_post(server + "/api/activity", json.loads(payload))
            ok_ids.append(rid)
        except Exception:
            break
    if ok_ids:
        con.executemany("DELETE FROM queue WHERE id=?", [(i,) for i in ok_ids])
        con.commit()
    con.close()


def main():
    cfg = load_config()
    server = cfg["SERVER_URL"]
    try:
        pc_number = int(cfg["PC_NUMBER"])
    except ValueError:
        print("PC_NUMBER must be a number, got %r" % cfg["PC_NUMBER"])
        sys.exit(1)
    active_poll = int(cfg.get("ACTIVE_POLL", 15))
    send_interval = int(cfg.get("SEND_INTERVAL", 10))
    queue_init()
    print("Lab watcher: PC %d -> %s (only logs while checked in)" % (pc_number, server))
    last_hist_time = 0
    # seed history cursor so old history is not re-sent
    _, last_hist_time = read_new_urls(0)
    while True:
        try:
            try:
                state = http_get(server + "/api/active?computer=%d" % pc_number)
            except Exception as e:
                print("[%s] server unreachable: %s" % (datetime.now().strftime("%H:%M:%S"), e))
                time.sleep(active_poll)
                continue
            if state.get("status") != "active":
                time.sleep(active_poll)
                continue
            queue_flush(server)
            app_name, title = get_active_window()
            new_urls, last_hist_time = read_new_urls(last_hist_time)
            if new_urls:
                for url, htitle, _t in new_urls:
                    payload = {"pc_number": pc_number, "app_name": app_name,
                               "window_title": (htitle or title)[:500], "url": url[:2000]}
                    try:
                        http_post(server + "/api/activity", payload)
                    except Exception:
                        queue_add(payload)
            else:
                if app_name or title:
                    payload = {"pc_number": pc_number, "app_name": app_name,
                               "window_title": title[:500], "url": ""}
                    try:
                        http_post(server + "/api/activity", payload)
                    except Exception:
                        queue_add(payload)
            time.sleep(send_interval)
        except KeyboardInterrupt:
            print("stopped")
            break
        except Exception as e:
            print("loop error: %s" % e)
            time.sleep(active_poll)


if __name__ == "__main__":
    main()
