import os
import sqlite3
import hashlib
import secrets
from datetime import datetime, timedelta
from functools import wraps

from flask import (
    Flask, render_template, request, redirect, url_for,
    session, flash, jsonify, send_file, g
)
from openpyxl import Workbook
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.units import mm
from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
from reportlab.lib.styles import getSampleStyleSheet

app = Flask(__name__)


def _positive_int_env(name, default, minimum=1):
    """Read a positive integer setting and fail with an actionable message."""
    raw_value = os.environ.get(name, str(default))
    try:
        value = int(raw_value)
    except ValueError as exc:
        raise RuntimeError(f"{name} must be an integer (received {raw_value!r})") from exc
    if value < minimum:
        raise RuntimeError(f"{name} must be at least {minimum} (received {value})")
    return value


def _load_secret_key():
    """Keep browser sessions valid across restarts without shipping a shared key."""
    configured = os.environ.get("LAB_SECRET_KEY")
    if configured:
        return configured
    secret_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".lab-secret")
    try:
        with open(secret_path, "r", encoding="utf-8") as secret_file:
            saved = secret_file.read().strip()
        if saved:
            return saved
    except FileNotFoundError:
        pass
    generated = secrets.token_hex(32)
    try:
        with open(secret_path, "x", encoding="utf-8") as secret_file:
            secret_file.write(generated)
    except FileExistsError:
        with open(secret_path, "r", encoding="utf-8") as secret_file:
            return secret_file.read().strip()
    return generated


app.secret_key = _load_secret_key()
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax")

DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logbook.db")
WATCHER_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "student-watcher", "watcher.py")

ADMIN_PASSWORD = os.environ.get("LAB_ADMIN_PASSWORD", "admin123")
IDLE_TIMEOUT_MINUTES = _positive_int_env("LAB_IDLE_TIMEOUT", 120)
SIGNAL_TIMEOUT_MINUTES = _positive_int_env("LAB_SIGNAL_TIMEOUT", 5, minimum=2)
DEFAULT_NUM_COMPUTERS = _positive_int_env("LAB_NUM_COMPUTERS", 30)


def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA journal_mode=WAL")
        g.db.execute("PRAGMA foreign_keys=ON")
    return g.db


@app.teardown_appcontext
def close_db(exception):
    db = g.pop("db", None)
    if db is not None:
        db.close()


@app.after_request
def add_security_headers(response):
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    return response


def init_db():
    db = sqlite3.connect(DB_PATH)
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA foreign_keys=ON")
    db.executescript("""
        CREATE TABLE IF NOT EXISTS computers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            number INTEGER UNIQUE NOT NULL,
            label TEXT,
            status TEXT NOT NULL DEFAULT 'free'
        );
        CREATE TABLE IF NOT EXISTS sessions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_name TEXT NOT NULL,
            user_class TEXT,
            computer_id INTEGER NOT NULL,
            check_in_time TEXT NOT NULL,
            check_out_time TEXT,
            duration_minutes REAL,
            FOREIGN KEY (computer_id) REFERENCES computers(id)
        );
        CREATE INDEX IF NOT EXISTS idx_sessions_computer ON sessions(computer_id);
        CREATE INDEX IF NOT EXISTS idx_sessions_checkin ON sessions(check_in_time);
        CREATE INDEX IF NOT EXISTS idx_sessions_checkout ON sessions(check_out_time);
        CREATE TABLE IF NOT EXISTS activity (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id INTEGER,
            pc_number INTEGER NOT NULL,
            user_name TEXT,
            app_name TEXT,
            window_title TEXT,
            url TEXT,
            search_query TEXT,
            created_at TEXT NOT NULL,
            FOREIGN KEY (session_id) REFERENCES sessions(id)
        );
        CREATE INDEX IF NOT EXISTS idx_activity_session ON activity(session_id);
        CREATE INDEX IF NOT EXISTS idx_activity_pc ON activity(pc_number);
        CREATE INDEX IF NOT EXISTS idx_activity_time ON activity(created_at);
        CREATE TABLE IF NOT EXISTS commands (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            pc_number INTEGER NOT NULL,
            action TEXT NOT NULL,
            payload TEXT,
            created_at TEXT NOT NULL,
            done_at TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_commands_pc ON commands(pc_number);
        CREATE TABLE IF NOT EXISTS announcements (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            message TEXT NOT NULL,
            created_at TEXT NOT NULL,
            active INTEGER NOT NULL DEFAULT 1
        );
    """)
    count = db.execute("SELECT COUNT(*) FROM computers").fetchone()[0]
    if count == 0:
        for i in range(1, DEFAULT_NUM_COMPUTERS + 1):
            db.execute(
                "INSERT INTO computers (number, label, status) VALUES (?, ?, 'free')",
                (i, f"PC {i}"),
            )
    db.commit()
    db.close()


def admin_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if not session.get("admin_logged_in"):
            return redirect(url_for("admin_login"))
        return f(*args, **kwargs)
    return decorated


def do_auto_logout(db):
    """Check out idle sessions. Returns count.
    - Sessions WITH watcher signal: checked out when no signal for
      SIGNAL_TIMEOUT_MINUTES (PC asleep, off, crashed, or watcher killed).
    - Sessions WITHOUT any signal (no watcher): old check_in-based idle rule.
    """
    now = datetime.now()
    signal_cutoff = (now - timedelta(minutes=SIGNAL_TIMEOUT_MINUTES)).isoformat()
    idle_cutoff = (now - timedelta(minutes=IDLE_TIMEOUT_MINUTES)).isoformat()
    stale = db.execute("""
        SELECT s.id, s.computer_id, s.check_in_time
        FROM sessions s
        WHERE s.check_out_time IS NULL AND (
            (SELECT MAX(a.created_at) FROM activity a WHERE a.session_id = s.id) < ?
            OR ((SELECT COUNT(*) FROM activity a WHERE a.session_id = s.id) = 0
                AND s.check_in_time < ?)
        )
    """, (signal_cutoff, idle_cutoff)).fetchall()
    for sess in stale:
        check_in = datetime.fromisoformat(sess["check_in_time"])
        duration = round((now - check_in).total_seconds() / 60, 1)
        db.execute(
            "UPDATE sessions SET check_out_time = ?, duration_minutes = ? WHERE id = ?",
            (now.isoformat(), duration, sess["id"]),
        )
        db.execute(
            "UPDATE computers SET status = 'free' WHERE id = ?",
            (sess["computer_id"],),
        )
    if stale:
        db.commit()
    return len(stale)


@app.route("/")
def index():
    db = get_db()
    auto_count = do_auto_logout(db)
    computers = db.execute(
        "SELECT id, number, label, status FROM computers ORDER BY number"
    ).fetchall()

    active_sessions = db.execute("""
        SELECT s.id, s.user_name, s.user_class, s.check_in_time, s.computer_id,
               c.number as comp_number, c.label as comp_label
        FROM sessions s
        JOIN computers c ON s.computer_id = c.id
        WHERE s.check_out_time IS NULL
        ORDER BY s.check_in_time DESC
    """).fetchall()

    free_computers = [c for c in computers if c["status"] == "free"]

    class_suggestions = [
        r[0] for r in db.execute(
            "SELECT DISTINCT user_class FROM sessions WHERE user_class IS NOT NULL ORDER BY user_class"
        ).fetchall()
    ]
    common_classes = [
        "Form 1A", "Form 1B", "Form 2A", "Form 2B",
        "Form 3A", "Form 3B", "Form 4A", "Form 4B",
        "Form 5A", "Form 5B", "Form 6A", "Form 6B",
        "Certificate Yr 1", "Certificate Yr 2",
        "Diploma Yr 1", "Diploma Yr 2",
    ]
    all_classes = sorted(set(class_suggestions + common_classes))

    auto_logout_threshold = (
        datetime.now() - timedelta(minutes=IDLE_TIMEOUT_MINUTES)
    ).isoformat()

    announcements = db.execute(
        "SELECT message FROM announcements WHERE active = 1 ORDER BY id DESC LIMIT 3"
    ).fetchall()

    return render_template(
        "index.html",
        computers=computers,
        free_computers=free_computers,
        active_sessions=active_sessions,
        class_suggestions=all_classes,
        auto_logout_threshold=auto_logout_threshold,
        announcements=announcements,
        auto_count=auto_count,
    )


@app.route("/checkin", methods=["POST"])
def checkin():
    db = get_db()
    user_name = request.form.get("user_name", "").strip()
    user_class = request.form.get("user_class", "").strip() or None
    computer_id = request.form.get("computer_id")

    if not user_name or not computer_id:
        flash("Please enter your name and select a computer.", "error")
        return redirect(url_for("index"))

    computer = db.execute(
        "SELECT id, status FROM computers WHERE id = ?", (computer_id,)
    ).fetchone()
    if not computer or computer["status"] != "free":
        flash("That computer is not available.", "error")
        return redirect(url_for("index"))

    already_checked_in = db.execute(
        "SELECT id FROM sessions WHERE TRIM(LOWER(user_name)) = TRIM(LOWER(?)) AND check_out_time IS NULL",
        (user_name,),
    ).fetchone()
    if already_checked_in:
        flash("You are already checked in. Please check out first.", "error")
        return redirect(url_for("index"))

    now = datetime.now().isoformat()
    cur = db.execute(
        "INSERT INTO sessions (user_name, user_class, computer_id, check_in_time) VALUES (?, ?, ?, ?)",
        (user_name, user_class, computer_id, now),
    )
    db.execute(
        "UPDATE computers SET status = 'occupied' WHERE id = ?", (computer_id,)
    )
    db.commit()

    # Ownership: only this browser (or admin) may check this session out.
    mine = session.get("my_sessions", [])
    mine.append(cur.lastrowid)
    session["my_sessions"] = mine

    flash(f"Checked in! Welcome, {user_name}.", "success")
    return redirect(url_for("index"))


@app.route("/healthz")
def healthz():
    """Small readiness check for startup scripts and LAN monitoring."""
    try:
        get_db().execute("SELECT 1").fetchone()
    except sqlite3.Error:
        return jsonify({"status": "unhealthy"}), 503
    return jsonify({"status": "ok"})


@app.route("/checkout/<int:session_id>", methods=["POST"])
def checkout(session_id):
    # Only the session owner (same browser) or admin may check out.
    if not session.get("admin_logged_in") and session_id not in session.get("my_sessions", []):
        flash("You can only check out your own session. Ask admin for help.", "error")
        return redirect(url_for("index"))

    db = get_db()
    sess = db.execute(
        "SELECT * FROM sessions WHERE id = ? AND check_out_time IS NULL",
        (session_id,),
    ).fetchone()
    if not sess:
        flash("Session not found or already checked out.", "error")
        return redirect(url_for("index"))

    now = datetime.now()
    check_in = datetime.fromisoformat(sess["check_in_time"])
    duration = round((now - check_in).total_seconds() / 60, 1)

    db.execute(
        "UPDATE sessions SET check_out_time = ?, duration_minutes = ? WHERE id = ?",
        (now.isoformat(), duration, session_id),
    )
    db.execute(
        "UPDATE computers SET status = 'free' WHERE id = ?",
        (sess["computer_id"],),
    )
    db.commit()

    mine = [i for i in session.get("my_sessions", []) if i != session_id]
    session["my_sessions"] = mine

    flash(f"Checked out. Duration: {duration:.0f} minutes.", "success")
    return redirect(url_for("index"))


@app.route("/auto-logout", methods=["POST"])
def auto_logout():
    db = get_db()
    count = do_auto_logout(db)
    if count:
        flash(f"Auto-logged out {count} idle session(s).", "info")
    return redirect(url_for("index"))


@app.route("/history")
@admin_required
def history():
    db = get_db()
    date_from = request.args.get("date_from", "")
    date_to = request.args.get("date_to", "")
    computer_filter = request.args.get("computer", "")
    search = request.args.get("search", "")

    query = """
        SELECT s.id, s.user_name, s.user_class, s.check_in_time, s.check_out_time,
               s.duration_minutes, c.number as comp_number, c.label as comp_label
        FROM sessions s
        JOIN computers c ON s.computer_id = c.id
        WHERE 1=1
    """
    params = []

    if date_from:
        query += " AND s.check_in_time >= ?"
        params.append(date_from + "T00:00:00")
    if date_to:
        query += " AND s.check_in_time <= ?"
        params.append(date_to + "T23:59:59")
    if computer_filter:
        query += " AND c.number = ?"
        params.append(computer_filter)
    if search:
        query += " AND s.user_name LIKE ?"
        params.append(f"%{search}%")

    query += " ORDER BY s.check_in_time DESC LIMIT 500"

    sessions = db.execute(query, params).fetchall()
    computers = db.execute("SELECT number FROM computers ORDER BY number").fetchall()

    return render_template(
        "history.html",
        sessions=sessions,
        computers=computers,
        date_from=date_from,
        date_to=date_to,
        computer_filter=computer_filter,
        search=search,
    )


@app.route("/reports")
@admin_required
def reports():
    db = get_db()
    period = request.args.get("period", "daily")
    date_from = request.args.get("date_from", "")
    date_to = request.args.get("date_to", "")

    today = datetime.now().date()
    if not date_from or not date_to:
        if period == "daily":
            date_from = today.isoformat()
            date_to = today.isoformat()
        elif period == "weekly":
            date_from = (today - timedelta(days=today.weekday())).isoformat()
            date_to = today.isoformat()
        elif period == "monthly":
            date_from = today.replace(day=1).isoformat()
            date_to = today.isoformat()

    query = """
        SELECT s.user_name, s.user_class, s.check_in_time, s.check_out_time,
               s.duration_minutes, c.number as comp_number
        FROM sessions s
        JOIN computers c ON s.computer_id = c.id
        WHERE s.check_in_time >= ? AND s.check_in_time <= ?
        ORDER BY s.check_in_time
    """
    sessions = db.execute(
        query, (date_from + "T00:00:00", date_to + "T23:59:59")
    ).fetchall()

    total_sessions = len(sessions)
    total_duration = sum(s["duration_minutes"] or 0 for s in sessions)
    unique_users = len(set(s["user_name"] for s in sessions))

    by_computer = {}
    for s in sessions:
        comp = f"PC {s['comp_number']}"
        by_computer.setdefault(comp, {"count": 0, "duration": 0})
        by_computer[comp]["count"] += 1
        by_computer[comp]["duration"] += s["duration_minutes"] or 0

    by_user = {}
    for s in sessions:
        name = s["user_name"]
        by_user.setdefault(name, {"count": 0, "duration": 0, "class": s["user_class"] or "Staff"})
        by_user[name]["count"] += 1
        by_user[name]["duration"] += s["duration_minutes"] or 0

    by_date = {}
    for s in sessions:
        d = s["check_in_time"][:10]
        by_date.setdefault(d, {"count": 0, "duration": 0})
        by_date[d]["count"] += 1
        by_date[d]["duration"] += s["duration_minutes"] or 0

    return render_template(
        "reports.html",
        sessions=sessions,
        period=period,
        date_from=date_from,
        date_to=date_to,
        total_sessions=total_sessions,
        total_duration=round(total_duration, 1),
        unique_users=unique_users,
        by_computer=by_computer,
        by_user=by_user,
        by_date=by_date,
    )


@app.route("/export/excel")
@admin_required
def export_excel():
    db = get_db()
    date_from = request.args.get("date_from", "2000-01-01")
    date_to = request.args.get("date_to", "2099-12-31")

    sessions = db.execute("""
        SELECT s.user_name, s.user_class, c.number, s.check_in_time,
               s.check_out_time, s.duration_minutes
        FROM sessions s
        JOIN computers c ON s.computer_id = c.id
        WHERE s.check_in_time >= ? AND s.check_in_time <= ?
        ORDER BY s.check_in_time DESC
    """, (date_from + "T00:00:00", date_to + "T23:59:59")).fetchall()

    wb = Workbook()
    ws = wb.active
    ws.title = "Lab Usage Log"

    headers = ["Name", "Class", "Computer", "Check In", "Check Out", "Duration (min)"]
    ws.append(headers)

    for s in sessions:
        ws.append([
            s["user_name"],
            s["user_class"] or "Staff",
            f"PC {s['number']}",
            s["check_in_time"].replace("T", " "),
            (s["check_out_time"] or "").replace("T", " "),
            round(s["duration_minutes"] or 0, 1),
        ])

    ws.auto_filter.ref = ws.dimensions

    filepath = os.path.join(app.root_path, "export.xlsx")
    wb.save(filepath)
    return send_file(filepath, as_attachment=True, download_name="lab_usage.xlsx")


@app.route("/export/pdf")
@admin_required
def export_pdf():
    db = get_db()
    date_from = request.args.get("date_from", "2000-01-01")
    date_to = request.args.get("date_to", "2099-12-31")

    sessions = db.execute("""
        SELECT s.user_name, s.user_class, c.number, s.check_in_time,
               s.check_out_time, s.duration_minutes
        FROM sessions s
        JOIN computers c ON s.computer_id = c.id
        WHERE s.check_in_time >= ? AND s.check_in_time <= ?
        ORDER BY s.check_in_time DESC
    """, (date_from + "T00:00:00", date_to + "T23:59:59")).fetchall()

    filepath = os.path.join(app.root_path, "report.pdf")
    doc = SimpleDocTemplate(filepath, pagesize=landscape(A4))
    styles = getSampleStyleSheet()
    elements = []

    elements.append(Paragraph("Computer Lab Usage Report", styles["Title"]))
    elements.append(Paragraph(
        f"Period: {date_from} to {date_to}", styles["Normal"]
    ))
    elements.append(Spacer(1, 10 * mm))

    data = [["Name", "Class", "PC", "Check In", "Check Out", "Duration (min)"]]
    for s in sessions:
        data.append([
            s["user_name"],
            s["user_class"] or "Staff",
            str(s["number"]),
            (s["check_in_time"] or "")[:16].replace("T", " "),
            (s["check_out_time"] or "Active")[:16].replace("T", " "),
            f"{(s['duration_minutes'] or 0):.1f}",
        ])

    table = Table(data, repeatRows=1)
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1e3a5f")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONTSIZE", (0, 0), (-1, 0), 8),
        ("FONTSIZE", (0, 1), (-1, -1), 7),
        ("ALIGN", (0, 0), (-1, -1), "LEFT"),
        ("GRID", (0, 0), (-1, -1), 0.5, colors.grey),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f0f0f0")]),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
    ]))
    elements.append(table)

    doc.build(elements)
    return send_file(filepath, as_attachment=True, download_name="lab_usage.pdf")


def extract_search_query(url):
    """Extract search terms from Google/Bing/YouTube/DuckDuckGo/Yahoo URLs."""
    if not url:
        return None
    try:
        from urllib.parse import urlparse, parse_qs
        p = urlparse(url.lower())
        q = parse_qs(p.query)
        host = p.netloc
        if "google." in host:
            return (q.get("q") or [None])[0]
        if "bing.com" in host:
            return (q.get("q") or [None])[0]
        if "duckduckgo.com" in host:
            return (q.get("q") or [None])[0]
        if "yahoo.com" in host:
            return (q.get("p") or [None])[0]
        if "youtube.com" in host:
            return (q.get("search_query") or [None])[0]
        if "yandex." in host:
            return (q.get("text") or [None])[0]
    except Exception:
        pass
    return None


@app.route("/api/active")
def api_active():
    """Watcher polls this: GET /api/active?computer=7 -> active session or free."""
    db = get_db()
    do_auto_logout(db)
    comp_number = request.args.get("computer", "").strip()
    if not comp_number:
        return jsonify({"error": "missing ?computer=<number>"}), 400
    try:
        comp_number_int = int(comp_number)
    except ValueError:
        return jsonify({"error": "computer must be a number"}), 400
    row = db.execute("""
        SELECT s.id as session_id, s.user_name, s.user_class, s.check_in_time,
               c.number as pc_number, c.label as pc_label
        FROM sessions s
        JOIN computers c ON s.computer_id = c.id
        WHERE c.number = ? AND s.check_out_time IS NULL
        ORDER BY s.check_in_time DESC LIMIT 1
    """, (comp_number_int,)).fetchone()
    if not row:
        return jsonify({"status": "free", "pc_number": comp_number_int})
    return jsonify({
        "status": "active",
        "session_id": row["session_id"],
        "user_name": row["user_name"],
        "user_class": row["user_class"],
        "check_in_time": row["check_in_time"],
        "pc_number": row["pc_number"],
    })


@app.route("/api/activity", methods=["POST"])
def api_activity():
    """Watcher posts activity. Body JSON: pc_number, app_name, window_title, url."""
    db = get_db()
    data = request.get_json(silent=True) or {}
    try:
        pc_number = int(data.get("pc_number"))
    except (TypeError, ValueError):
        return jsonify({"error": "pc_number required"}), 400
    app_name = (data.get("app_name") or "")[:200]
    window_title = (data.get("window_title") or "")[:500]
    url = (data.get("url") or "")[:2000]
    if not app_name and not window_title and not url:
        return jsonify({"error": "empty activity"}), 400

    sess = db.execute("""
        SELECT s.id, s.user_name, s.computer_id, s.check_in_time FROM sessions s
        JOIN computers c ON s.computer_id = c.id
        WHERE c.number = ? AND s.check_out_time IS NULL
        ORDER BY s.check_in_time DESC LIMIT 1
    """, (pc_number,)).fetchone()
    if not sess:
        return jsonify({"status": "ignored", "reason": "no active session on this PC"}), 200

    search_query = extract_search_query(url)
    now = datetime.now().isoformat()
    db.execute("""
        INSERT INTO activity (session_id, pc_number, user_name, app_name, window_title, url, search_query, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
    """, (sess["id"], pc_number, sess["user_name"], app_name, window_title, url or None, search_query, now))
    db.commit()
    if app_name == "BLOCKED":
        # Social-media violation: check the student out immediately.
        now_dt = datetime.now()
        check_in = datetime.fromisoformat(sess["check_in_time"])
        duration = round((now_dt - check_in).total_seconds() / 60, 1)
        db.execute(
            "UPDATE sessions SET check_out_time = ?, duration_minutes = ? WHERE id = ?",
            (now_dt.isoformat(), duration, sess["id"]),
        )
        db.execute("UPDATE computers SET status = 'free' WHERE id = ?", (sess["computer_id"],))
        db.commit()
    return jsonify({"status": "ok", "session_id": sess["id"]})


@app.route("/api/watcher/hash")
def api_watcher_hash():
    """Watcher self-update check: returns sha256 of server's watcher.py."""
    try:
        with open(WATCHER_PATH, "rb") as f:
            digest = hashlib.sha256(f.read()).hexdigest()
        return jsonify({"sha256": digest})
    except OSError:
        return jsonify({"error": "watcher not found"}), 404


@app.route("/api/watcher/download")
def api_watcher_download():
    """Watcher self-update payload."""
    return send_file(WATCHER_PATH, as_attachment=False, download_name="watcher.py")


@app.route("/api/commands")
def api_commands():
    """Watcher polls: GET /api/commands?computer=7 -> pending commands."""
    db = get_db()
    try:
        pc_number = int(request.args.get("computer", 0))
    except (TypeError, ValueError):
        return jsonify({"error": "computer must be a number"}), 400
    cutoff = (datetime.now() - timedelta(minutes=60)).isoformat()
    rows = db.execute(
        "SELECT id, action, payload FROM commands WHERE pc_number = ? AND done_at IS NULL AND created_at > ? ORDER BY id"
    , (pc_number, cutoff)).fetchall()
    return jsonify({"commands": [dict(r) for r in rows]})


@app.route("/api/commands/<int:cmd_id>/done", methods=["POST"])
def api_command_done(cmd_id):
    db = get_db()
    db.execute("UPDATE commands SET done_at = ? WHERE id = ?",
               (datetime.now().isoformat(), cmd_id))
    db.commit()
    return jsonify({"status": "ok"})


@app.route("/admin/command", methods=["POST"])
@admin_required
def admin_command():
    db = get_db()
    try:
        pc_number = int(request.form.get("pc_number", 0))
    except (TypeError, ValueError):
        flash("Invalid PC number.", "error")
        return redirect(url_for("admin"))
    action = request.form.get("action", "close_browser")
    if action not in ("close_browser", "message"):
        flash("Unknown action.", "error")
        return redirect(url_for("admin"))
    payload = (request.form.get("message") or "")[:300] if action == "message" else ""
    db.execute("DELETE FROM commands WHERE pc_number = ? AND action = ? AND done_at IS NULL",
               (pc_number, action))
    db.execute(
        "INSERT INTO commands (pc_number, action, payload, created_at) VALUES (?, ?, ?, ?)",
        (pc_number, action, payload, datetime.now().isoformat()),
    )
    db.commit()
    flash(f"Command sent to PC {pc_number}.", "success")
    return redirect(url_for("admin"))


@app.route("/admin/ranking")
@admin_required
def admin_ranking():
    """Student of the Month: responsible use = sessions/time/days minus social violations."""
    from calendar import monthrange
    month = request.args.get("month", "")
    today = datetime.now()
    try:
        year, mon = map(int, (month or today.strftime("%Y-%m")).split("-"))
        last_day = monthrange(year, mon)[1]
    except ValueError:
        year, mon, last_day = today.year, today.month, monthrange(today.year, today.month)[1]
    month = f"{year:04d}-{mon:02d}"
    db = get_db()
    ranking = _ranking_rows(db, month)
    return render_template("ranking.html", ranking=ranking, month=month)


@app.route("/admin/activity")
@admin_required
def admin_activity():
    db = get_db()
    session_filter = request.args.get("session_id", "")
    pc_filter = request.args.get("pc", "")
    search = request.args.get("search", "")
    groups = []
    if not session_filter and not pc_filter and not search:
        groups = db.execute("""
            SELECT TRIM(LOWER(user_name)) AS key,
                   MAX(user_name) AS user_name,
                   COUNT(*) AS events,
                   SUM(CASE WHEN app_name = 'BLOCKED' THEN 1 ELSE 0 END) AS blocked,
                   COUNT(DISTINCT session_id) AS sessions,
                   MAX(created_at) AS last_seen
            FROM activity
            GROUP BY key
            ORDER BY last_seen DESC
        """).fetchall()
    query = """
        SELECT a.id, a.session_id, a.pc_number, a.user_name, a.app_name,
               a.window_title, a.url, a.search_query, a.created_at
        FROM activity a WHERE 1=1
    """
    params = []
    if session_filter:
        query += " AND a.session_id = ?"
        params.append(session_filter)
    if pc_filter:
        query += " AND a.pc_number = ?"
        params.append(pc_filter)
    if search:
        query += " AND (a.window_title LIKE ? OR a.url LIKE ? OR a.search_query LIKE ? OR a.user_name LIKE ?)"
        params.extend([f"%{search}%"] * 4)
    query += " ORDER BY a.created_at DESC LIMIT 500"
    rows = db.execute(query, params).fetchall()
    return render_template(
        "activity.html", rows=rows, groups=groups,
        session_filter=session_filter, pc_filter=pc_filter, search=search,
    )


@app.route("/admin/announcements", methods=["POST"])
@admin_required
def add_announcement():
    db = get_db()
    msg = request.form.get("message", "").strip()
    if msg:
        db.execute(
            "INSERT INTO announcements (message, created_at, active) VALUES (?, ?, 1)",
            (msg[:500], datetime.now().isoformat()),
        )
        db.commit()
        flash("Announcement posted.", "success")
    return redirect(url_for("admin"))


@app.route("/admin/announcement/<int:ann_id>/toggle", methods=["POST"])
@admin_required
def toggle_announcement(ann_id):
    db = get_db()
    db.execute("UPDATE announcements SET active = 1 - active WHERE id = ?", (ann_id,))
    db.commit()
    return redirect(url_for("admin"))


@app.route("/admin/announcement/<int:ann_id>/delete", methods=["POST"])
@admin_required
def delete_announcement(ann_id):
    db = get_db()
    db.execute("DELETE FROM announcements WHERE id = ?", (ann_id,))
    db.commit()
    return redirect(url_for("admin"))


@app.route("/admin/dashboard")
@admin_required
def admin_dashboard():
    db = get_db()
    today = datetime.now().date().isoformat()
    computers = db.execute("SELECT status FROM computers").fetchall()
    free = sum(1 for c in computers if c["status"] == "free")
    occupied = sum(1 for c in computers if c["status"] == "occupied")
    maint = sum(1 for c in computers if c["status"] == "maintenance")
    day = db.execute("""
        SELECT COUNT(*) AS n, COALESCE(SUM(duration_minutes), 0) AS mins,
               COUNT(DISTINCT user_name) AS users
        FROM sessions WHERE check_in_time >= ?
    """, (today + "T00:00:00",)).fetchone()
    blocks = db.execute("""
        SELECT COUNT(*) FROM activity
        WHERE app_name = 'BLOCKED' AND created_at >= ?
    """, (today + "T00:00:00",)).fetchone()[0]
    live = db.execute("""
        SELECT s.id, s.user_name, c.number AS pc,
               MAX(a.created_at) AS last_seen
        FROM sessions s
        JOIN computers c ON s.computer_id = c.id
        LEFT JOIN activity a ON a.session_id = s.id
        WHERE s.check_out_time IS NULL
        GROUP BY s.id ORDER BY last_seen
    """).fetchall()
    recent_blocks = db.execute("""
        SELECT user_name, pc_number, window_title, url, created_at
        FROM activity WHERE app_name = 'BLOCKED'
        ORDER BY created_at DESC LIMIT 10
    """).fetchall()
    return render_template(
        "dashboard.html", free=free, occupied=occupied, maint=maint,
        day_sessions=day["n"], day_minutes=round(day["mins"] or 0, 1),
        day_users=day["users"], day_blocks=blocks,
        live=live, recent_blocks=recent_blocks,
        now=datetime.now().isoformat(),
    )


def _ranking_rows(db, month):
    from calendar import monthrange
    year, mon = map(int, month.split("-"))
    last_day = monthrange(year, mon)[1]
    start, end = f"{month}-01T00:00:00", f"{month}-{last_day:02d}T23:59:59"
    sessions = db.execute("""
        SELECT user_name, user_class, check_in_time, duration_minutes
        FROM sessions WHERE check_in_time >= ? AND check_in_time <= ?
    """, (start, end)).fetchall()
    violations = db.execute("""
        SELECT user_name, COUNT(*) AS n FROM activity
        WHERE app_name = 'BLOCKED' AND created_at >= ? AND created_at <= ?
        GROUP BY user_name
    """, (start, end)).fetchall()
    viol = {r["user_name"].strip().lower(): r["n"] for r in violations}
    board = {}
    spellings = {}
    for s in sessions:
        key = (s["user_name"] or "").strip().lower()
        b = board.setdefault(key, {
            "class": s["user_class"] or "Staff",
            "sessions": 0, "minutes": 0.0, "days": set(),
        })
        b["sessions"] += 1
        b["minutes"] += s["duration_minutes"] or 0
        b["days"].add(s["check_in_time"][:10])
        spellings.setdefault(key, {})
        spellings[key][(s["user_name"] or "").strip()] = spellings[key].get((s["user_name"] or "").strip(), 0) + 1
    ranking = []
    for key, b in board.items():
        name = max(spellings[key], key=spellings[key].get)
        v = viol.get(key, 0)
        score = b["sessions"] * 10 + b["minutes"] / 10 + len(b["days"]) * 5 - v * 50
        ranking.append({
            "name": name, "class": b["class"], "sessions": b["sessions"],
            "hours": round(b["minutes"] / 60, 1), "days": len(b["days"]),
            "violations": v, "score": round(max(score, 0), 1),
        })
    ranking.sort(key=lambda r: (-r["score"], -r["days"], r["name"]))
    return ranking


@app.route("/export/ranking/excel")
@admin_required
def export_ranking_excel():
    db = get_db()
    month = request.args.get("month", datetime.now().strftime("%Y-%m"))
    ranking = _ranking_rows(db, month)
    wb = Workbook()
    ws = wb.active
    ws.title = "Ranking " + month
    ws.append(["Rank", "Name", "Class", "Sessions", "Hours", "Days", "Violations", "Score"])
    for i, r in enumerate(ranking, 1):
        ws.append([i, r["name"], r["class"], r["sessions"], r["hours"], r["days"], r["violations"], r["score"]])
    ws.auto_filter.ref = ws.dimensions
    filepath = os.path.join(app.root_path, "ranking.xlsx")
    wb.save(filepath)
    return send_file(filepath, as_attachment=True, download_name=f"ranking_{month}.xlsx")


@app.route("/export/ranking/pdf")
@admin_required
def export_ranking_pdf():
    db = get_db()
    month = request.args.get("month", datetime.now().strftime("%Y-%m"))
    ranking = _ranking_rows(db, month)
    filepath = os.path.join(app.root_path, "ranking.pdf")
    doc = SimpleDocTemplate(filepath, pagesize=landscape(A4))
    styles = getSampleStyleSheet()
    elements = [Paragraph(f"Student of the Month - {month}", styles["Title"]), Spacer(1, 10 * mm)]
    data = [["Rank", "Name", "Class", "Sessions", "Hours", "Days", "Violations", "Score"]]
    for i, r in enumerate(ranking, 1):
        data.append([str(i), r["name"], r["class"], str(r["sessions"]),
                     str(r["hours"]), str(r["days"]), str(r["violations"]), str(r["score"])])
    table = Table(data, repeatRows=1)
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1e3a5f")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONTSIZE", (0, 0), (-1, 0), 8),
        ("FONTSIZE", (0, 1), (-1, -1), 7),
        ("GRID", (0, 0), (-1, -1), 0.5, colors.grey),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f0f0f0")]),
    ]))
    elements.append(table)
    doc.build(elements)
    return send_file(filepath, as_attachment=True, download_name=f"ranking_{month}.pdf")


@app.route("/admin/login", methods=["GET", "POST"])
def admin_login():
    if request.method == "POST":
        password = request.form.get("password", "")
        if password == ADMIN_PASSWORD:
            session["admin_logged_in"] = True
            return redirect(url_for("admin"))
        flash("Incorrect password.", "error")
    return render_template("login.html")


@app.route("/admin/logout")
def admin_logout():
    session.pop("admin_logged_in", None)
    return redirect(url_for("index"))


@app.route("/admin")
@admin_required
def admin():
    db = get_db()
    computers = db.execute("""
        SELECT c.id, c.number, c.label, c.status,
               s.id AS occupant_session, s.user_name AS occupant,
               s.check_in_time AS occupant_since
        FROM computers c
        LEFT JOIN sessions s ON s.computer_id = c.id AND s.check_out_time IS NULL
        ORDER BY c.number
    """).fetchall()

    active_count = db.execute(
        "SELECT COUNT(*) FROM sessions WHERE check_out_time IS NULL"
    ).fetchone()[0]

    announcements = db.execute(
        "SELECT * FROM announcements ORDER BY id DESC LIMIT 10"
    ).fetchall()

    return render_template(
        "admin.html",
        computers=computers,
        active_count=active_count,
        idle_timeout=IDLE_TIMEOUT_MINUTES,
        signal_timeout=SIGNAL_TIMEOUT_MINUTES,
        announcements=announcements,
    )


@app.route("/admin/computer/<int:comp_id>/status", methods=["POST"])
@admin_required
def set_computer_status(comp_id):
    db = get_db()
    status = request.form.get("status", "free")

    if status == "free":
        occupied = db.execute(
            "SELECT id FROM sessions WHERE computer_id = ? AND check_out_time IS NULL",
            (comp_id,),
        ).fetchone()
        if occupied:
            flash("Cannot set to free: there is an active session on this computer.", "error")
            return redirect(url_for("admin"))

    db.execute(
        "UPDATE computers SET status = ? WHERE id = ?", (status, comp_id)
    )
    db.commit()
    flash(f"Computer status updated to {status}.", "success")
    return redirect(url_for("admin"))


@app.route("/admin/session/<int:session_id>/delete", methods=["POST"])
@admin_required
def delete_session(session_id):
    db = get_db()
    sess = db.execute(
        "SELECT * FROM sessions WHERE id = ?", (session_id,)
    ).fetchone()
    if sess:
        if not sess["check_out_time"]:
            db.execute(
                "UPDATE computers SET status = 'free' WHERE id = ?",
                (sess["computer_id"],),
            )
        db.execute("DELETE FROM activity WHERE session_id = ?", (session_id,))
        db.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
        db.commit()
        flash("Log entry deleted.", "success")
    return redirect(url_for("history"))


@app.route("/admin/session/<int:session_id>/edit", methods=["POST"])
@admin_required
def edit_session(session_id):
    db = get_db()
    user_name = request.form.get("user_name", "").strip()
    user_class = request.form.get("user_class", "").strip() or None

    if not user_name:
        flash("Name cannot be empty.", "error")
        return redirect(url_for("history"))

    db.execute(
        "UPDATE sessions SET user_name = ?, user_class = ? WHERE id = ?",
        (user_name, user_class, session_id),
    )
    db.commit()
    flash("Log entry updated.", "success")
    return redirect(url_for("history"))


@app.route("/admin/add-computers", methods=["POST"])
@admin_required
def add_computers():
    db = get_db()
    count = db.execute("SELECT COUNT(*) FROM computers").fetchone()[0]
    how_many = int(request.form.get("how_many", 5))

    for i in range(count + 1, count + how_many + 1):
        db.execute(
            "INSERT INTO computers (number, label, status) VALUES (?, ?, 'free')",
            (i, f"PC {i}"),
        )
    db.commit()
    flash(f"Added {how_many} new computer(s).", "success")
    return redirect(url_for("admin"))


@app.route("/admin/delete-computer/<int:comp_id>", methods=["POST"])
@admin_required
def delete_computer(comp_id):
    db = get_db()
    active = db.execute(
        "SELECT id FROM sessions WHERE computer_id = ? AND check_out_time IS NULL",
        (comp_id,),
    ).fetchone()
    if active:
        flash("Cannot delete: computer has an active session.", "error")
        return redirect(url_for("admin"))

    db.execute("DELETE FROM computers WHERE id = ?", (comp_id,))
    db.commit()
    flash("Computer removed.", "success")
    return redirect(url_for("admin"))


@app.route("/admin/config", methods=["POST"])
@admin_required
def update_config():
    global IDLE_TIMEOUT_MINUTES, SIGNAL_TIMEOUT_MINUTES
    IDLE_TIMEOUT_MINUTES = int(request.form.get("idle_timeout", IDLE_TIMEOUT_MINUTES))
    SIGNAL_TIMEOUT_MINUTES = max(2, int(request.form.get("signal_timeout", SIGNAL_TIMEOUT_MINUTES)))
    flash(f"Idle timeout {IDLE_TIMEOUT_MINUTES} min, no-signal checkout {SIGNAL_TIMEOUT_MINUTES} min.", "success")
    return redirect(url_for("admin"))


if __name__ == "__main__":
    init_db()
    host = os.environ.get("LAB_HOST", "127.0.0.1")
    port = _positive_int_env("LAB_PORT", 5000)
    try:
        from waitress import serve
        print(f"Serving with waitress on http://{host}:{port}")
        serve(app, host=host, port=port, threads=16)
    except ImportError:
        app.run(host=host, port=port, debug=False)
