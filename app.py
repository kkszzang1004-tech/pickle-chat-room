import contextlib
import datetime
import hmac
import json
import os
import re
import sqlite3
import time
import uuid

from flask import Flask, abort, jsonify, request, send_file, send_from_directory

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("DB_PATH", os.path.join(BASE_DIR, "chat.db"))
SEED_PATH = os.environ.get("AVATARS_SEED_PATH", os.path.join(BASE_DIR, "avatars_seed.json"))
UPLOAD_DIR = os.environ.get("ATTACHMENTS_DIR", os.path.join(BASE_DIR, "uploads"))
WELCOME_BODY = "안녕하세요! 여기는 우리 채팅방이에요. 편하게 말 걸어 주세요. 😊"
ADMIN_PIN = os.environ.get("ADMIN_PIN", "1004")
MAX_AVATAR_CHARS = 300000  # generous ceiling; the browser sends ~10-20KB JPEG data URLs
MAX_ATTACHMENT_BYTES = int(os.environ.get("MAX_ATTACHMENT_BYTES", str(25 * 1024 * 1024)))
MAX_ATTACHMENT_MB = max(1, MAX_ATTACHMENT_BYTES // (1024 * 1024))

# Only listed types can be attached. Everything not starting with image/, video/
# or audio/ is handed back as a download, never rendered inline by the browser.
ALLOWED_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".webm": "video/webm",
    ".mov": "video/quicktime",
    ".ogv": "video/ogg",
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".wav": "audio/wav",
    ".ogg": "audio/ogg",
    ".pdf": "application/pdf",
    ".txt": "text/plain",
    ".md": "text/markdown",
    ".csv": "text/csv",
    ".json": "application/json",
    ".zip": "application/zip",
    ".doc": "application/msword",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xls": "application/vnd.ms-excel",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".ppt": "application/vnd.ms-powerpoint",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".hwp": "application/x-hwp",
    ".hwpx": "application/hwp+zip",
    ".apk": "application/vnd.android.package-archive",
}
INLINE_PREFIXES = ("image/", "video/", "audio/")

app = Flask(__name__, static_folder=None)
# multipart overhead on top of the file itself
app.config["MAX_CONTENT_LENGTH"] = MAX_ATTACHMENT_BYTES + 2 * 1024 * 1024

MSG_SELECT = """
    SELECT m.id, m.sender_name, m.is_ai, m.body, m.created_at, m.attachment_id,
           a.name AS a_name, a.mime AS a_mime, a.size AS a_size
      FROM messages m
      LEFT JOIN attachments a ON a.id = m.attachment_id
"""


class AttachmentError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.message = message
        self.status = status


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


def attachment_dict(attachment_id, name, mime, size):
    if not attachment_id:
        return None
    return {
        "id": attachment_id,
        "url": "/api/attachments/" + attachment_id,
        "name": name or "첨부",
        "mime": mime or "application/octet-stream",
        "size": int(size or 0),
    }


def row_to_dict(row):
    return {
        "id": row["id"],
        "sender_name": row["sender_name"],
        "is_ai": bool(row["is_ai"]),
        "body": row["body"],
        "created_at": row["created_at"],
        "attachment": attachment_dict(
            row["attachment_id"], row["a_name"], row["a_mime"], row["a_size"]
        )
        if "attachment_id" in row.keys()
        else None,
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
    if pin is None and hasattr(data, "get"):
        pin = data.get("pin")
    if pin is None:
        pin = request.args.get("pin")
    return str(pin).strip() if pin is not None else ""


def admin_ok(data=None):
    pin = request_pin(data)
    return bool(pin) and hmac.compare_digest(pin, str(ADMIN_PIN))


def clean_filename(name):
    name = str(name or "").replace("\\", "/").split("/")[-1]
    name = re.sub(r"[\x00-\x1f\x7f]", "", name).strip()
    if not name or name in (".", ".."):
        name = "file"
    return name[:120]


def store_upload(file_storage):
    """Stream an uploaded file to disk and register it. Raises AttachmentError."""
    name = clean_filename(file_storage.filename)
    ext = os.path.splitext(name)[1].lower()
    mime = ALLOWED_TYPES.get(ext)
    if not mime:
        raise AttachmentError(
            "이 형식의 파일은 첨부할 수 없어요. 사진·영상·문서 파일만 보낼 수 있어요."
        )
    attachment_id = uuid.uuid4().hex
    stored_name = attachment_id + ext
    os.makedirs(UPLOAD_DIR, exist_ok=True)
    dest = os.path.join(UPLOAD_DIR, stored_name)
    total = 0
    try:
        with open(dest, "wb") as out:
            while True:
                chunk = file_storage.stream.read(256 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_ATTACHMENT_BYTES:
                    raise AttachmentError(
                        "파일이 너무 커요. 최대 %dMB까지 보낼 수 있어요." % MAX_ATTACHMENT_MB,
                        413,
                    )
                out.write(chunk)
        if total == 0:
            raise AttachmentError("빈 파일은 보낼 수 없어요.")
    except Exception:
        try:
            os.remove(dest)
        except OSError:
            pass
        raise
    with db() as conn:
        conn.execute(
            "INSERT INTO attachments (id, stored_name, name, mime, size, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (attachment_id, stored_name, name, mime, total, now_iso()),
        )
    return {
        "id": attachment_id,
        "url": "/api/attachments/" + attachment_id,
        "name": name,
        "mime": mime,
        "size": total,
    }


def claim_attachment(conn, attachment_id):
    """Check an uploaded attachment exists and was not already posted."""
    attachment_id = str(attachment_id or "").strip()[:64]
    if not attachment_id:
        return None
    row = conn.execute(
        "SELECT * FROM attachments WHERE id = ?", (attachment_id,)
    ).fetchone()
    if row is None:
        raise AttachmentError("첨부 파일을 찾을 수 없어요. 다시 올려 주세요.", 404)
    if row["message_id"] is not None:
        raise AttachmentError("이미 보낸 첨부예요. 다시 올려 주세요.", 409)
    return row["id"]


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


def cleanup_orphan_attachments(max_age_hours=24):
    """Drop uploads that were never sent (aborted or replaced previews)."""
    cutoff = (
        datetime.datetime.now(datetime.timezone.utc)
        - datetime.timedelta(hours=max_age_hours)
    ).isoformat(timespec="seconds")
    with db() as conn:
        rows = conn.execute(
            "SELECT id, stored_name FROM attachments "
            "WHERE message_id IS NULL AND created_at < ?",
            (cutoff,),
        ).fetchall()
        for row in rows:
            conn.execute("DELETE FROM attachments WHERE id = ?", (row["id"],))
    for row in rows:
        try:
            os.remove(os.path.join(UPLOAD_DIR, row["stored_name"]))
        except OSError:
            pass
    return len(rows)


def init_db():
    os.makedirs(UPLOAD_DIR, exist_ok=True)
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
        # Older databases predate attachments; add the column in place.
        columns = {r["name"] for r in conn.execute("PRAGMA table_info(messages)").fetchall()}
        if "attachment_id" not in columns:
            conn.execute("ALTER TABLE messages ADD COLUMN attachment_id TEXT")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS attachments (
                id TEXT PRIMARY KEY,
                stored_name TEXT NOT NULL,
                name TEXT NOT NULL,
                mime TEXT NOT NULL,
                size INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                message_id INTEGER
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
    cleanup_orphan_attachments()
    load_seed_avatars()


@app.errorhandler(413)
def payload_too_large(_error):
    return (
        jsonify(
            {"error": "파일이 너무 커요. 최대 %dMB까지 보낼 수 있어요." % MAX_ATTACHMENT_MB}
        ),
        413,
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
                MSG_SELECT + " WHERE m.id > ? ORDER BY m.id ASC LIMIT 200", (after,)
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM ("
                + MSG_SELECT
                + " ORDER BY m.id DESC LIMIT 200) ORDER BY id ASC"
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


def _create_message(sender_name, body, is_ai, attachment_id):
    body = body[:2000]
    with db() as conn:
        attachment_id = claim_attachment(conn, attachment_id)
        cur = conn.execute(
            "INSERT INTO messages (sender_name, is_ai, body, created_at, attachment_id) "
            "VALUES (?, ?, ?, ?, ?)",
            (sender_name, 1 if is_ai else 0, body, now_iso(), attachment_id),
        )
        message_id = cur.lastrowid
        if attachment_id:
            conn.execute(
                "UPDATE attachments SET message_id = ? WHERE id = ?",
                (message_id, attachment_id),
            )
        row = conn.execute(MSG_SELECT + " WHERE m.id = ?", (message_id,)).fetchone()
    return row_to_dict(row)


@app.route("/api/messages", methods=["POST"])
def create_message():
    # Two shapes are accepted: JSON with an already uploaded attachment_id, or a
    # single multipart/form-data request carrying the file itself.
    if request.mimetype and request.mimetype.startswith("multipart/form-data"):
        data = request.form
        uploaded = request.files.get("file") or request.files.get("attachment")
        attachment_id = str(data.get("attachment_id", "")).strip()[:64] or None
        if uploaded is not None and uploaded.filename:
            try:
                attachment_id = store_upload(uploaded)["id"]
            except AttachmentError as exc:
                return jsonify({"error": exc.message}), exc.status
        sender_name = str(data.get("sender_name", "")).strip()[:40]
        body = str(data.get("body", "")).strip()[:2000]
        is_ai = str(data.get("is_ai", "")).strip().lower() in ("1", "true", "yes", "on")
    else:
        data = request.get_json(silent=True) or {}
        sender_name = str(data.get("sender_name", "")).strip()[:40]
        body = str(data.get("body", "")).strip()[:2000]
        is_ai = bool(data.get("is_ai", False))
        attachment_id = str(data.get("attachment_id", "")).strip()[:64] or None

    if not sender_name or (not body and not attachment_id):
        return jsonify({"error": "sender_name and body (or attachment) are required"}), 400

    try:
        message = _create_message(sender_name, body, is_ai, attachment_id)
    except AttachmentError as exc:
        return jsonify({"error": exc.message}), exc.status
    return jsonify({"message": message}), 201


@app.route("/api/messages/<int:message_id>", methods=["DELETE"])
def delete_message(message_id):
    data = request.get_json(silent=True) or {}
    if not admin_ok(data):
        return jsonify({"error": "관리자 PIN이 필요합니다"}), 403
    removed_file = None
    with db() as conn:
        row = conn.execute(
            "SELECT attachment_id FROM messages WHERE id = ?", (message_id,)
        ).fetchone()
        if row is None:
            return jsonify({"error": "메시지를 찾을 수 없어요"}), 404
        attachment_id = row["attachment_id"]
        conn.execute("DELETE FROM messages WHERE id = ?", (message_id,))
        if attachment_id:
            att = conn.execute(
                "SELECT stored_name FROM attachments WHERE id = ?", (attachment_id,)
            ).fetchone()
            if att:
                removed_file = att["stored_name"]
            conn.execute("DELETE FROM attachments WHERE id = ?", (attachment_id,))
    if removed_file:
        try:
            os.remove(os.path.join(UPLOAD_DIR, removed_file))
        except OSError:
            pass
    return jsonify({"ok": True, "removed": True})


@app.route("/api/upload", methods=["POST"])
def upload_attachment():
    uploaded = request.files.get("file") or request.files.get("attachment")
    if uploaded is None or not uploaded.filename:
        return jsonify({"error": "첨부할 파일이 없어요."}), 400
    try:
        attachment = store_upload(uploaded)
    except AttachmentError as exc:
        return jsonify({"error": exc.message}), exc.status
    return jsonify({"attachment": attachment}), 201


@app.route("/api/attachments/<attachment_id>")
def serve_attachment(attachment_id):
    with db() as conn:
        row = conn.execute(
            "SELECT * FROM attachments WHERE id = ?", (str(attachment_id)[:64],)
        ).fetchone()
    if row is None:
        abort(404)
    path = os.path.join(UPLOAD_DIR, row["stored_name"])
    if not os.path.exists(path):
        abort(404)
    inline = str(row["mime"]).startswith(INLINE_PREFIXES)
    resp = send_file(
        path,
        mimetype=row["mime"],
        conditional=True,  # honours Range so <video> can seek and stream
        download_name=row["name"],
        as_attachment=not inline,
        max_age=31536000,
    )
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    return resp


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
