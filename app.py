import contextlib
import datetime
import os
import sqlite3
import time

from flask import Flask, jsonify, request, send_from_directory

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("DB_PATH", os.path.join(BASE_DIR, "chat.db"))
WELCOME_BODY = "안녕하세요! 여기는 우리 채팅방이에요. 편하게 말 걸어 주세요. 😊"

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
        count = conn.execute("SELECT COUNT(*) AS c FROM messages").fetchone()["c"]
        if count == 0:
            conn.execute(
                "INSERT INTO messages (sender_name, is_ai, body, created_at) VALUES (?, ?, ?, ?)",
                ("카리나", 1, WELCOME_BODY, now_iso()),
            )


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

    return jsonify(
        {
            "messages": [row_to_dict(r) for r in rows],
            "online_users": [
                {"client_id": r["client_id"], "name": r["sender_name"]}
                for r in online_rows
            ],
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


init_db()


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 5000)))
