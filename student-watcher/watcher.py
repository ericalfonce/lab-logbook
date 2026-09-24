"""
Lab Logbook - Student PC Watcher (Windows, stdlib only).
Tracks active app/window + Chrome/Edge URLs ONLY while checked in,
and POSTs to the central server on LAN.

Config (watcher-config.txt next to this file, KEY=VALUE lines):
  SERVER_URL=http://ICT:5000
  FALLBACK_URL=http://192.168.1.36:5000
  PC_NUMBER=7
  ACTIVE_POLL=15      seconds between /api/active checks when free
  SEND_INTERVAL=10    seconds between activity posts when active

Run on student login via install-student.bat (Startup folder).
No keylogging, no passwords, no screen capture.
"""
import ctypes
import json
import logging
import logging.handlers
import os
import shutil
import socket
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
LOG_PATH = os.path.join(BASE_DIR, "watcher.log")
LOCK_PATH = os.path.join(BASE_DIR, "watcher.lock")

DEFAULTS = {
    "SERVER_URL": "http://ICT:5000",
    "FALLBACK_URL": "http://192.168.1.46:5000",
    "PC_NUMBER": "1",
    "ACTIVE_POLL": "15",
    "SEND_INTERVAL": "10",
    "AUTO_UPDATE": "1",
    "BLOCKED_DOMAINS": "facebook.com,instagram.com,tiktok.com,x.com,twitter.com,snapchat.com,whatsapp.com,wa.me,telegram.org,t.me,discord.com,reddit.com,pinterest.com,youtube.com,youtu.be,googlevideo.com,youtube-nocookie.com,ytimg.com,twitch.tv,kick.com,vimeo.com,dailymotion.com,dai.ly,threads.net,messenger.com,tumblr.com",
    "BLOCK_MESSAGE": "Social media is blocked during lab sessions.",
    "TITLE_KEYWORDS": "youtube,youtu.be,tiktok,facebook,instagram,twitter,x.com,snapchat,discord,reddit,whatsapp,telegram,pinterest,twitch,kick,vimeo,dailymotion,threads,messenger,tumblr",
}


def is_blocked_url(url, blocked):
    """True if url's host matches a blocked domain (incl. subdomains)."""
    if not url:
        return None
    try:
        from urllib.parse import urlparse
        host = (urlparse(url).hostname or "").lower()
        if not host:
            return None
        for d in blocked:
            d = d.strip().lower()
            if d and (host == d or host.endswith("." + d)):
                return d
        # Google serves video from odd hosts like rr1---googlevideo.com
        if "googlevideo.com" in blocked and "googlevideo.com" in host:
            return "googlevideo.com"
    except Exception:
        pass
    return None


BROWSER_EXES = {"chrome.exe", "msedge.exe", "firefox.exe", "brave.exe",
                "opera.exe", "opera_gx.exe", "ApplicationFrameHost.exe"}


def title_block_hit(app_name, window_title, keywords):
    """Backup detection for Firefox/Incognito/apps (no history written)."""
    if not window_title or (app_name or "").lower() not in BROWSER_EXES:
        return None
    t = window_title.lower()
    for k in keywords:
        k = k.strip().lower()
        if k and k in t:
            return k
    return None


def warn_popup(text):
    """Top-most warning box. Never raises."""
    try:
        ctypes.windll.user32.MessageBoxW(None, text, "LabWatcher - Access blocked", 0x40 | 0x1000)
    except Exception:
        pass


def kill_browsers():
    """Close browsers to interrupt blocked pages. Never raises."""
    try:
        import subprocess
        for exe in ("chrome.exe", "msedge.exe", "firefox.exe",
                    "brave.exe", "opera.exe", "opera_gx.exe"):
            subprocess.run(["taskkill", "/F", "/IM", exe],
                           capture_output=True, timeout=10)
    except Exception:
        pass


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
    for k in ("SERVER_URL", "FALLBACK_URL", "PC_NUMBER"):
        env = os.environ.get("LAB_" + k)
        if env:
            cfg[k] = env
    cfg["SERVER_URL"] = cfg["SERVER_URL"].rstrip("/")
    cfg["FALLBACK_URL"] = (cfg.get("FALLBACK_URL") or "").rstrip("/")
    return cfg


def server_bases(cfg):
    """Primary (hostname) first, IP fallback second."""
    bases = [cfg["SERVER_URL"]]
    if cfg.get("FALLBACK_URL") and cfg["FALLBACK_URL"] != cfg["SERVER_URL"]:
        bases.append(cfg["FALLBACK_URL"])
    return bases


def setup_logging():
    log = logging.getLogger("watcher")
    log.setLevel(logging.INFO)
    fh = logging.handlers.RotatingFileHandler(LOG_PATH, maxBytes=256 * 1024, backupCount=2, encoding="utf-8")
    fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(fh)
    if sys.stdout and sys.stdout.isatty():
        ch = logging.StreamHandler(sys.stdout)
        ch.setFormatter(logging.Formatter("[%(asctime)s] %(message)s", "%H:%M:%S"))
        log.addHandler(ch)
    return log


_lock_fh = None


def single_instance(log):
    """Exit if another watcher copy is already running (lockfile, with retry)."""
    global _lock_fh
    import msvcrt
    for _ in range(6):
        try:
            _lock_fh = open(LOCK_PATH, "w")
            _lock_fh.write(str(os.getpid()))
            _lock_fh.flush()
            msvcrt.locking(_lock_fh.fileno(), msvcrt.LK_NBLCK, 1)
            return True
        except (OSError, IOError):
            time.sleep(2)
    log.error("another watcher instance is running, exiting")
    return False


def _local_sha256():
    try:
        import hashlib
        with open(os.path.abspath(__file__), "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()
    except OSError:
        return ""


_last_update_check = 0


def maybe_self_update(bases, cfg, log):
    """Replace watcher.py from server when hash differs, then restart."""
    global _last_update_check
    if str(cfg.get("AUTO_UPDATE", "1")) != "1":
        return
    now = time.time()
    if now - _last_update_check < 150:
        return
    _last_update_check = now
    try:
        _used, data = try_bases(bases, http_get_raw, "/api/watcher/hash")
        remote = (data.get("sha256") or "")
        if not remote or remote == _local_sha256():
            return
        log.info("updating watcher to %s", remote[:12])
        _used2, code = try_bases(bases, http_get_bytes, "/api/watcher/download")
        import hashlib
        if hashlib.sha256(code).hexdigest() != remote:
            log.error("update hash mismatch, aborting")
            return
        me = os.path.abspath(__file__)
        bak = me + ".bak"
        try:
            if os.path.exists(bak):
                os.remove(bak)
            os.rename(me, bak)
        except OSError as e:
            log.error("update backup failed: %s", e)
            return
        with open(me, "wb") as f:
            f.write(code)
        log.info("updated, restarting")
        import subprocess
        subprocess.Popen([sys.executable, me])
        sys.exit(0)
    except SystemExit:
        raise
    except Exception as e:
        log.warning("self-update failed: %s", e)


def http_get_bytes(url, timeout=30):
    req = urllib.request.Request(url, method="GET")
    with _no_proxy_opener.open(req, timeout=timeout) as r:
        return r.read()


def resolve_base(base):
    """Rewrite hostname to its IPv4 address (avoids dead-IPv6 stalls)."""
    try:
        from urllib.parse import urlsplit, urlunsplit
        parts = urlsplit(base)
        host = parts.hostname or ""
        if not host or host.replace(".", "").isdigit():
            return base
        infos = socket.getaddrinfo(host, parts.port or 80, socket.AF_INET, socket.SOCK_STREAM)
        ip = infos[0][4][0]
        netloc = ip + (":" + str(parts.port) if parts.port else "")
        if "@" in (parts.netloc or ""):
            netloc = parts.netloc.split("@")[0] + "@" + netloc
        return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))
    except Exception:
        return base


def fresh_bases(cfg):
    """Re-resolve each poll cycle so DHCP IP changes are picked up."""
    seen = []
    for b in ([resolve_base(x) for x in server_bases(cfg)]):
        if b not in seen:
            seen.append(b)
    return seen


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
def history_sources():
    """Return [(path, kind)] where kind is 'chrome' or 'firefox'."""
    local = os.environ.get("LOCALAPPDATA", "")
    roaming = os.environ.get("APPDATA", "")
    out = []
    for p in (os.path.join(local, r"Google\Chrome\User Data\Default\History"),
              os.path.join(local, r"Microsoft\Edge\User Data\Default\History")):
        if os.path.exists(p):
            out.append((p, "chrome"))
    ff_base = os.path.join(roaming, r"Mozilla\Firefox\Profiles")
    if os.path.isdir(ff_base):
        try:
            profiles = sorted(os.listdir(ff_base))
        except OSError:
            profiles = []
        for prof in profiles:
            p = os.path.join(ff_base, prof, "places.sqlite")
            if os.path.exists(p):
                out.append((p, "firefox"))
    return out


_cursors = {}
_mtimes = {}


def read_new_urls(seed=False):
    """Return [(url, title)]. Per-file cursors; seed=True only advances cursors.
    Skips files whose mtime is unchanged (saves CPU/disk x30 PCs)."""
    out = []
    for src, kind in history_sources():
        try:
            mtime = os.path.getmtime(src)
        except OSError:
            continue
        last = _cursors.get(src, 0)
        if not seed and _mtimes.get(src) == mtime and src in _cursors:
            continue
        _mtimes[src] = mtime
        newest = last
        try:
            tmp = os.path.join(tempfile.gettempdir(),
                               "lab_hist_%d_%d.db" % (os.getpid(), abs(hash(src)) % 10000))
            shutil.copyfile(src, tmp)
            if kind == "firefox" and os.path.exists(src + "-wal"):
                try:
                    shutil.copyfile(src + "-wal", tmp + "-wal")
                except OSError:
                    pass
            con = sqlite3.connect(tmp)
            if kind == "chrome":
                rows = con.execute(
                    "SELECT url, title, last_visit_time FROM urls "
                    "WHERE last_visit_time > ? ORDER BY last_visit_time ASC LIMIT 50",
                    (last,),
                ).fetchall()
            else:
                rows = con.execute(
                    "SELECT url, title, last_visit_date FROM moz_places "
                    "WHERE last_visit_date IS NOT NULL AND last_visit_date > ? "
                    "ORDER BY last_visit_date ASC LIMIT 50",
                    (last,),
                ).fetchall()
            con.close()
            try:
                os.remove(tmp)
            except OSError:
                pass
            try:
                os.remove(tmp + "-wal")
            except OSError:
                pass
            for url, title, t in rows:
                t = t or 0
                if t > newest:
                    newest = t
                if not seed:
                    out.append((url or "", title or ""))
            _cursors[src] = newest
        except Exception:
            continue
    return out


# ---------- http helpers (urllib, stdlib) ----------
# Bypass system proxy: school proxies break LAN calls (browser has its own
# bypass list, Python does not). Watcher only talks to the LAN server.
_no_proxy_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def http_get(url, timeout=8):
    req = urllib.request.Request(url, method="GET")
    with _no_proxy_opener.open(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def http_post(url, payload, timeout=8):
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"}, method="POST")
    with _no_proxy_opener.open(req, timeout=timeout) as r:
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


def try_bases(bases, fn, *args):
    """Try each server base (hostname, then IP fallback). Returns (base, result)."""
    last_err = None
    for base in bases:
        try:
            return base, fn(base + args[0], *args[1:])
        except Exception as e:
            last_err = e
    raise last_err


def run_remote_commands(bases, pc_number):
    """Poll server for admin commands (close tabs / message). Never raises."""
    try:
        _used, data = try_bases(bases, http_get_raw, "/api/commands?computer=%d" % pc_number)
    except Exception:
        return
    cmds = data.get("commands") or []
    for cmd in cmds:
        cid = cmd.get("id")
        action = cmd.get("action")
        try:
            if action == "close_browser":
                kill_browsers()
            elif action == "message" and cmd.get("payload"):
                warn_popup(cmd["payload"])
            try_bases(bases, http_post_raw, "/api/commands/%s/done" % cid, {})
        except Exception:
            continue


def queue_flush(bases):
    con = sqlite3.connect(QUEUE_DB)
    rows = con.execute("SELECT id, payload FROM queue ORDER BY id LIMIT 50").fetchall()
    ok_ids = []
    for rid, payload in rows:
        try:
            try_bases(bases, http_post_raw, "/api/activity", json.loads(payload))
            ok_ids.append(rid)
        except Exception:
            break
    if ok_ids:
        con.executemany("DELETE FROM queue WHERE id=?", [(i,) for i in ok_ids])
        con.commit()
    con.close()


def http_post_raw(url, payload, timeout=8):
    return http_post(url, payload, timeout)


def main():
    log = setup_logging()
    try:
        if not single_instance(log):
            print("another watcher instance is running, exiting")
            return
        cfg = load_config()
        try:
            pc_number = int(cfg["PC_NUMBER"])
        except ValueError:
            log.error("PC_NUMBER must be a number, got %r", cfg["PC_NUMBER"])
            sys.exit(1)
        active_poll = int(cfg.get("ACTIVE_POLL", 15))
        send_interval = int(cfg.get("SEND_INTERVAL", 10))
        queue_init()
        blocked = [d for d in (cfg.get("BLOCKED_DOMAINS") or "").split(",") if d.strip()]
        block_msg = cfg.get("BLOCK_MESSAGE") or "Social media is blocked during lab sessions."
        log.info("Lab watcher: PC %d -> %s (only logs while checked in)", pc_number, " / ".join(server_bases(cfg)))
        if blocked:
            log.info("Blocking %d social domains while checked in.", len(blocked))
        title_keywords = [k for k in (cfg.get("TITLE_KEYWORDS") or "").split(",") if k.strip()]
        # seed history cursors so old history is not re-sent
        read_new_urls(seed=True)
        while True:
            bases = fresh_bases(cfg)
            maybe_self_update(bases, cfg, log)
            run_remote_commands(bases, pc_number)
            try:
                try:
                    _used, state = try_bases(bases, http_get_raw, "/api/active?computer=%d" % pc_number)
                except Exception as e:
                    log.warning("server unreachable (%s): %s", " / ".join(bases), e)
                    time.sleep(active_poll)
                    continue
                if state.get("status") != "active":
                    # advance cursors so free-period browsing never replays as "new"
                    read_new_urls()
                    time.sleep(active_poll)
                    continue
                queue_flush(bases)
                app_name, title = get_active_window()
                new_urls = read_new_urls()
                # Social-media block: only enforced during an active (checked-in) session.
                blocked_hit = None
                if blocked and new_urls:
                    for url, _ht in new_urls:
                        hit = is_blocked_url(url, blocked)
                        if hit:
                            blocked_hit = (hit, url)
                            break
                if not blocked_hit and title_keywords:
                    tk = title_block_hit(app_name, title, title_keywords)
                    if tk:
                        blocked_hit = (tk, "")
                if blocked_hit:
                    hit_domain, hit_url = blocked_hit
                    violation = {"pc_number": pc_number, "app_name": "BLOCKED",
                                 "window_title": ("Blocked: %s %s" % (hit_domain, title))[:500],
                                 "url": (hit_url or "")[:2000]}
                    try:
                        try_bases(bases, http_post_raw, "/api/activity", violation)
                    except Exception:
                        queue_add(violation)
                    warn_popup("%s\n\nBlocked: %s" % (block_msg, hit_domain))
                    kill_browsers()
                    read_new_urls()
                    time.sleep(send_interval)
                    continue
                if new_urls:
                    for url, htitle in new_urls:
                        payload = {"pc_number": pc_number, "app_name": app_name,
                                   "window_title": (htitle or title)[:500], "url": url[:2000]}
                        try:
                            try_bases(bases, http_post_raw, "/api/activity", payload)
                        except Exception:
                            queue_add(payload)
                else:
                    if app_name or title:
                        payload = {"pc_number": pc_number, "app_name": app_name,
                                   "window_title": title[:500], "url": ""}
                        try:
                            try_bases(bases, http_post_raw, "/api/activity", payload)
                        except Exception:
                            queue_add(payload)
                time.sleep(send_interval)
            except KeyboardInterrupt:
                log.info("stopped")
                break
            except Exception as e:
                log.exception("loop error: %s", e)
                time.sleep(active_poll)
    except Exception:
        logging.getLogger("watcher").exception("fatal error")


def http_get_raw(url, timeout=8):
    return http_get(url, timeout)


if __name__ == "__main__":
    main()
