import contextlib
import datetime
import hmac
import json
import os
import sqlite3
import time

from flask import Flask, jsonify, request, send_from_directory

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("DB_PATH", os.path.join(BASE_DIR, "chat.db"))
SEED_PATH = os.environ.get("AVATARS_SEED_PATH", os.path.join(BASE_DIR, "avatars_seed.json"))
WELCOME_BODY = "안녕하세요! 여기는 우리 채팅방이에요. 편하게 말 걸어 주세요. 😊"
ADMIN_PIN = os.environ.get("ADMIN_PIN", "1004")
MAX_AVATAR_CHARS = 300000  # generous ceiling; the browser sends ~10-20KB JPEG data URLs

app = Flask(__name__, static_folder=None)


PRESENCE_TTL_MS = 20000


def now_iso():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def now_ms():
    return int(time.time() * 1000)


@contextlib.contextmanager
def db():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def row_to_dict(row):
    return {
        "id": row["id"],
        "sender_name": row["sender_name"],
        "is_ai": bool(row["is_ai"]),
        "body": row["body"],
        "created_at": row["created_at"],
    }


def get_avatars_version(conn):
    row = conn.execute("SELECT value FROM meta WHERE key = 'avatars_version'").fetchone()
    try:
        return int(row["value"]) if row else 0
    except (TypeError, ValueError):
        return 0


def bump_avatars_version(conn):
    version = get_avatars_version(conn) + 1
    conn.execute(
        "INSERT INTO meta (key, value) VALUES ('avatars_version', ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (str(version),),
    )
    return version


def valid_avatar_data(value):
    if not isinstance(value, str):
        return False
    value = value.strip()
    if not value.startswith("data:image/"):
        return False
    if ";base64," not in value:
        return False
    return len(value) <= MAX_AVATAR_CHARS


def request_pin(data=None):
    """The admin PIN may arrive in a header, a JSON body, or a query string."""
    pin = request.headers.get("X-Admin-Pin")
    if pin is None and isinstance(data, dict):
        pin = data.get("pin")
    if pin is None:
        pin = request.args.get("pin")
    return str(pin).strip() if pin is not None else ""


def admin_ok(data=None):
    pin = request_pin(data)
    return bool(pin) and hmac.compare_digest(pin, str(ADMIN_PIN))


def load_seed_avatars():
    """Insert any avatars baked into avatars_seed.json; never overwrites existing ones."""
    if not os.path.exists(SEED_PATH):
        return 0
    try:
        with open(SEED_PATH, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return 0
    if not isinstance(data, dict):
        return 0
    inserted = 0
    with db() as conn:
        for raw_name, raw_avatar in data.items():
            name = str(raw_name).strip()[:40]
            if not name or not valid_avatar_data(raw_avatar):
                continue
            cur = conn.execute(
                "INSERT INTO avatars (sender_name, avatar_data, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(sender_name) DO NOTHING",
                (name, raw_avatar.strip(), now_ms()),
            )
            inserted += cur.rowcount
        if inserted:
            bump_avatars_version(conn)
    return inserted


def init_db():
    with db() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                sender_name TEXT NOT NULL,
                is_ai INTEGER NOT NULL DEFAULT 0,
                body TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS presence (
                client_id TEXT PRIMARY KEY,
                sender_name TEXT NOT NULL,
                last_seen INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS avatars (
                sender_name TEXT PRIMARY KEY,
                avatar_data TEXT NOT NULL,
                updated_at INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """
        )
        count = conn.execute("SELECT COUNT(*) AS c FROM messages").fetchone()["c"]
        if count == 0:
            conn.execute(
                "INSERT INTO messages (sender_name, is_ai, body, created_at) VALUES (?, ?, ?, ?)",
                ("카리나", 1, WELCOME_BODY, now_iso()),
            )
    load_seed_avatars()


@app.route("/")
def index():
    return send_from_directory(BASE_DIR, "index.html")


@app.route("/health")
def health():
    return jsonify({"ok": True})


@app.route("/api/messages", methods=["GET"])
def list_messages():
    after = request.args.get("after", default=0, type=int) or 0
    client_id = str(request.args.get("client_id", "")).strip()[:64]
    name = str(request.args.get("name", "")).strip()[:40]
    current_ms = now_ms()
    with db() as conn:
        if after:
            rows = conn.execute(
                "SELECT * FROM messages WHERE id > ? ORDER BY id ASC LIMIT 200",
                (after,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM (SELECT * FROM messages ORDER BY id DESC LIMIT 200) ORDER BY id ASC"
            ).fetchall()

        conn.execute(
            "DELETE FROM presence WHERE last_seen < ?", (current_ms - PRESENCE_TTL_MS,)
        )
        if client_id:
            conn.execute(
                """
                INSERT INTO presence (client_id, sender_name, last_seen)
                VALUES (?, ?, ?)
                ON CONFLICT(client_id) DO UPDATE SET
                    sender_name = excluded.sender_name,
                    last_seen = excluded.last_seen
                """,
                (client_id, name or "익명", current_ms),
            )
        online_rows = conn.execute(
            "SELECT client_id, sender_name FROM presence ORDER BY last_seen DESC"
        ).fetchall()
        avatars_version = get_avatars_version(conn)
        avatars_updated_at = conn.execute(
            "SELECT COALESCE(MAX(updated_at), 0) AS t FROM avatars"
        ).fetchone()["t"]

    return jsonify(
        {
            "messages": [row_to_dict(r) for r in rows],
            "online_users": [
                {"client_id": r["client_id"], "name": r["sender_name"]}
                for r in online_rows
            ],
            "avatars_version": avatars_version,
            "avatars_updated_at": avatars_updated_at,
        }
    )


@app.route("/api/messages", methods=["POST"])
def create_message():
    data = request.get_json(silent=True) or {}
    sender_name = str(data.get("sender_name", "")).strip()[:40]
    body = str(data.get("body", "")).strip()[:2000]
    is_ai = bool(data.get("is_ai", False))
    if not sender_name or not body:
        return jsonify({"error": "sender_name and body are required"}), 400

    with db() as conn:
        cur = conn.execute(
            "INSERT INTO messages (sender_name, is_ai, body, created_at) VALUES (?, ?, ?, ?)",
            (sender_name, 1 if is_ai else 0, body, now_iso()),
        )
        row = conn.execute("SELECT * FROM messages WHERE id = ?", (cur.lastrowid,)).fetchone()
    return jsonify({"message": row_to_dict(row)}), 201


@app.route("/api/avatars", methods=["GET"])
def list_avatars():
    with db() as conn:
        rows = conn.execute(
            "SELECT sender_name, avatar_data, updated_at FROM avatars ORDER BY sender_name"
        ).fetchall()
        version = get_avatars_version(conn)
    avatars = {r["sender_name"]: r["avatar_data"] for r in rows}
    updated_at = max([r["updated_at"] for r in rows], default=0)
    return jsonify(
        {
            "avatars": avatars,
            "avatars_version": version,
            "avatars_updated_at": updated_at,
        }
    )


@app.route("/api/avatars", methods=["POST"])
def save_avatar():
    data = request.get_json(silent=True) or {}
    if not admin_ok(data):
        return jsonify({"error": "관리자 PIN이 필요합니다"}), 403
    name = str(data.get("sender_name", "")).strip()[:40]
    avatar = data.get("avatar_data")
    if not name:
        return jsonify({"error": "sender_name is required"}), 400
    if not valid_avatar_data(avatar):
        return jsonify({"error": "avatar_data must be an image data URL"}), 400
    avatar = avatar.strip()
    ts = now_ms()
    with db() as conn:
        conn.execute(
            """
            INSERT INTO avatars (sender_name, avatar_data, updated_at) VALUES (?, ?, ?)
            ON CONFLICT(sender_name) DO UPDATE SET
                avatar_data = excluded.avatar_data,
                updated_at = excluded.updated_at
            """,
            (name, avatar, ts),
        )
        version = bump_avatars_version(conn)
    return jsonify(
        {
            "ok": True,
            "sender_name": name,
            "avatars_version": version,
            "avatars_updated_at": ts,
        }
    )


@app.route("/api/avatars/<path:name>", methods=["DELETE"])
def delete_avatar(name):
    data = request.get_json(silent=True)
    if not admin_ok(data if isinstance(data, dict) else None):
        return jsonify({"error": "관리자 PIN이 필요합니다"}), 403
    target = str(name).strip()[:40]
    with db() as conn:
        cur = conn.execute("DELETE FROM avatars WHERE sender_name = ?", (target,))
        removed = cur.rowcount
        version = bump_avatars_version(conn) if removed else get_avatars_version(conn)
    return jsonify({"ok": True, "removed": bool(removed), "avatars_version": version})


@app.route("/api/admin/verify", methods=["POST"])
def verify_admin():
    data = request.get_json(silent=True) or {}
    if not admin_ok(data):
        return jsonify({"ok": False, "error": "PIN이 맞지 않습니다"}), 403
    return jsonify({"ok": True})


init_db()


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
