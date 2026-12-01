#!/usr/bin/env python3
"""Small single-server backend for the Threadline account-to-account chat demo."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import time
import threading
from collections import defaultdict, deque
from http import cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse


ROOT = Path(__file__).resolve().parent
DATABASE = Path(os.environ.get("THREADLINE_DB", ROOT / "threadline.sqlite3"))
HOST = os.environ.get("THREADLINE_HOST", "127.0.0.1")
PORT = int(os.environ.get("PORT", "8000"))
COOKIE_NAME = "threadline_session"
SESSION_SECONDS = 60 * 60 * 24 * 30
PASSWORD_ITERATIONS = 310_000
EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s.]+(?:\.[^@\s.]+)+$")
AUTH_ATTEMPTS: dict[tuple[str, str], deque[float]] = defaultdict(deque)
AUTH_ATTEMPTS_LOCK = threading.Lock()


class ClosingConnection(sqlite3.Connection):
    def __exit__(self, exc_type, exc_value, traceback):
        try:
            return super().__exit__(exc_type, exc_value, traceback)
        finally:
            self.close()


def connect_db() -> sqlite3.Connection:
    db = sqlite3.connect(DATABASE, timeout=10, factory=ClosingConnection)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    return db


def initialize_db() -> None:
    DATABASE.parent.mkdir(parents=True, exist_ok=True)
    with connect_db() as db:
        db.execute("PRAGMA journal_mode = WAL")
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                email TEXT NOT NULL UNIQUE COLLATE NOCASE,
                password_hash TEXT NOT NULL,
                password_salt BLOB NOT NULL,
                created_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS sessions (
                token_hash BLOB PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                expires_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                sender_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                recipient_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                body TEXT NOT NULL,
                created_at INTEGER NOT NULL,
                CHECK(sender_id != recipient_id)
            );
            CREATE INDEX IF NOT EXISTS messages_sender_recipient
                ON messages(sender_id, recipient_id, id);
            CREATE INDEX IF NOT EXISTS messages_recipient_sender
                ON messages(recipient_id, sender_id, id);
            CREATE INDEX IF NOT EXISTS sessions_expiry ON sessions(expires_at);
            """
        )
        db.execute("DELETE FROM sessions WHERE expires_at <= ?", (int(time.time()),))


def encode_json(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False).encode("utf-8")


class Handler(BaseHTTPRequestHandler):
    server_version = "Threadline/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: object) -> None:
        super().log_message(fmt, *args)

    def send_json(self, status: int, value: object, extra_headers: dict[str, str] | None = None) -> None:
        body = encode_json(value)
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; connect-src 'self'; img-src 'self' data:; base-uri 'none'; frame-ancestors 'none'")
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def send_error_json(self, status: int, message: str, extra_headers: dict[str, str] | None = None) -> None:
        self.send_json(status, {"error": message}, extra_headers)

    def read_json(self) -> dict[str, object]:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError as exc:
            raise ValueError("Invalid request length.") from exc
        if length < 1 or length > 16_384:
            raise ValueError("Request body must be between 1 byte and 16 KB.")
        if self.headers.get_content_type() != "application/json":
            raise ValueError("Expected an application/json request.")
        try:
            value = json.loads(self.rfile.read(length))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise ValueError("Request body is not valid JSON.") from exc
        if not isinstance(value, dict):
            raise ValueError("Request body must be a JSON object.")
        return value

    def check_origin(self) -> None:
        origin = self.headers.get("Origin")
        if not origin:
            return
        parsed = urlparse(origin)
        if parsed.netloc.lower() != self.headers.get("Host", "").lower():
            raise PermissionError("Cross-origin requests are not allowed.")

    def session_user(self) -> sqlite3.Row | None:
        raw_cookie = self.headers.get("Cookie", "")
        jar = cookies.SimpleCookie()
        try:
            jar.load(raw_cookie)
        except cookies.CookieError:
            return None
        morsel = jar.get(COOKIE_NAME)
        if morsel is None:
            return None
        token_hash = hashlib.sha256(morsel.value.encode("ascii", "ignore")).digest()
        with connect_db() as db:
            return db.execute(
                """SELECT users.id, users.name, users.email
                   FROM sessions JOIN users ON users.id = sessions.user_id
                   WHERE sessions.token_hash = ? AND sessions.expires_at > ?""",
                (token_hash, int(time.time())),
            ).fetchone()

    def require_user(self) -> sqlite3.Row | None:
        user = self.session_user()
        if user is None:
            self.send_error_json(401, "Please sign in to continue.")
        return user

    def set_session_cookie(self, token: str, max_age: int) -> str:
        jar = cookies.SimpleCookie()
        jar[COOKIE_NAME] = token
        jar[COOKIE_NAME]["path"] = "/"
        jar[COOKIE_NAME]["httponly"] = True
        jar[COOKIE_NAME]["samesite"] = "Lax"
        jar[COOKIE_NAME]["max-age"] = str(max_age)
        if os.environ.get("THREADLINE_HTTPS") == "1":
            jar[COOKIE_NAME]["secure"] = True
        return jar[COOKIE_NAME].OutputString()

    def auth_rate_limited(self, action: str) -> bool:
        key = (self.client_address[0], action)
        now = time.time()
        window, maximum = (3600, 5) if action == "register" else (900, 10)
        with AUTH_ATTEMPTS_LOCK:
            attempts = AUTH_ATTEMPTS[key]
            while attempts and attempts[0] <= now - window:
                attempts.popleft()
            if len(attempts) >= maximum:
                retry_after = max(1, int(window - (now - attempts[0])))
                self.send_error_json(
                    429,
                    "Too many attempts. Please wait before trying again.",
                    {"Retry-After": str(retry_after)},
                )
                return True
            attempts.append(now)
        return False

    def create_session(self, user_id: int) -> str:
        token = secrets.token_urlsafe(32)
        with connect_db() as db:
            db.execute(
                "INSERT INTO sessions(token_hash, user_id, expires_at) VALUES (?, ?, ?)",
                (hashlib.sha256(token.encode("ascii")).digest(), user_id, int(time.time()) + SESSION_SECONDS),
            )
        return token

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path == "/api/me":
            user = self.session_user()
            if user is None:
                self.send_error_json(401, "Please sign in.")
            else:
                self.send_json(200, {"user": dict(user)})
            return
        if path == "/api/conversations":
            user = self.require_user()
            if user is None:
                return
            with connect_db() as db:
                rows = db.execute(
                    """SELECT u.id, u.name, u.email, m.body AS last_message, m.created_at AS last_at
                       FROM (
                           SELECT CASE WHEN sender_id = ? THEN recipient_id ELSE sender_id END AS peer_id,
                                  MAX(id) AS last_id
                           FROM messages WHERE sender_id = ? OR recipient_id = ?
                           GROUP BY peer_id
                       ) recent
                       JOIN users u ON u.id = recent.peer_id
                       JOIN messages m ON m.id = recent.last_id
                       ORDER BY m.id DESC""",
                    (user["id"], user["id"], user["id"]),
                ).fetchall()
            self.send_json(200, {"conversations": [dict(row) for row in rows]})
            return
        if path == "/api/messages":
            user = self.require_user()
            if user is None:
                return
            query = parse_qs(urlparse(self.path).query)
            try:
                peer_id = int(query.get("with", [""])[0])
                after = max(0, int(query.get("after", ["0"])[0]))
            except ValueError:
                self.send_error_json(400, "A valid conversation and message cursor are required.")
                return
            if peer_id < 1 or peer_id == user["id"]:
                self.send_error_json(400, "Choose another account to message.")
                return
            with connect_db() as db:
                peer = db.execute("SELECT id FROM users WHERE id = ?", (peer_id,)).fetchone()
                if peer is None:
                    self.send_error_json(404, "That account could not be found.")
                    return
                rows = db.execute(
                    """SELECT id, sender_id, recipient_id, body, created_at
                       FROM messages
                       WHERE id > ? AND (
                         (sender_id = ? AND recipient_id = ?) OR
                         (sender_id = ? AND recipient_id = ?)
                       )
                       ORDER BY id ASC LIMIT 200""",
                    (after, user["id"], peer_id, peer_id, user["id"]),
                ).fetchall()
            self.send_json(200, {"messages": [dict(row) for row in rows]})
            return
        if path == "/":
            self.serve_index()
            return
        if path == "/app.js":
            self.serve_script()
            return
        self.send_error_json(404, "Not found.")

    def serve_index(self) -> None:
        try:
            body = (ROOT / "index.html").read_bytes()
        except OSError:
            self.send_error_json(500, "The app page could not be read.")
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; connect-src 'self'; img-src 'self' data:; base-uri 'none'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(body)

    def serve_script(self) -> None:
        try:
            body = (ROOT / "app.js").read_bytes()
        except OSError:
            self.send_error_json(500, "The app script could not be read.")
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/javascript; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; connect-src 'self'; img-src 'self' data:; base-uri 'none'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:
        try:
            self.check_origin()
            data = self.read_json()
        except PermissionError as exc:
            self.send_error_json(403, str(exc))
            return
        except ValueError as exc:
            self.send_error_json(400, str(exc))
            return

        path = urlparse(self.path).path
        if path == "/api/register":
            self.register(data)
        elif path == "/api/login":
            self.login(data)
        elif path == "/api/logout":
            self.logout()
        elif path == "/api/users/find":
            self.find_user(data)
        elif path == "/api/messages":
            self.send_message(data)
        else:
            self.send_error_json(404, "Not found.")

    def register(self, data: dict[str, object]) -> None:
        if self.auth_rate_limited("register"):
            return
        name = data.get("name")
        email = data.get("email")
        password = data.get("password")
        if not all(isinstance(value, str) for value in (name, email, password)):
            self.send_error_json(400, "Name, email, and password are required.")
            return
        name = name.strip()
        email = email.strip().lower()
        if not 1 <= len(name) <= 60:
            self.send_error_json(400, "Name must be between 1 and 60 characters.")
            return
        if not EMAIL_RE.fullmatch(email):
            self.send_error_json(400, "Enter a valid email address.")
            return
        if not 12 <= len(password) <= 128:
            self.send_error_json(400, "Password must be between 12 and 128 characters.")
            return
        salt = secrets.token_bytes(16)
        password_hash = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PASSWORD_ITERATIONS)
        try:
            with connect_db() as db:
                cursor = db.execute(
                    "INSERT INTO users(name, email, password_hash, password_salt, created_at) VALUES (?, ?, ?, ?, ?)",
                    (name, email, password_hash.hex(), salt, int(time.time())),
                )
                user_id = cursor.lastrowid
        except sqlite3.IntegrityError:
            self.send_error_json(409, "An account with that email already exists.")
            return
        token = self.create_session(user_id)
        self.send_json(
            201,
            {"user": {"id": user_id, "name": name, "email": email}},
            {"Set-Cookie": self.set_session_cookie(token, SESSION_SECONDS)},
        )

    def login(self, data: dict[str, object]) -> None:
        if self.auth_rate_limited("login"):
            return
        email = data.get("email")
        password = data.get("password")
        if not isinstance(email, str) or not isinstance(password, str):
            self.send_error_json(400, "Email and password are required.")
            return
        with connect_db() as db:
            user = db.execute("SELECT * FROM users WHERE email = ? COLLATE NOCASE", (email.strip(),)).fetchone()
        if user is None:
            self.send_error_json(401, "Email or password is incorrect.")
            return
        actual = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), user["password_salt"], PASSWORD_ITERATIONS
        )
        if not hmac.compare_digest(actual.hex(), user["password_hash"]):
            self.send_error_json(401, "Email or password is incorrect.")
            return
        token = self.create_session(user["id"])
        self.send_json(
            200,
            {"user": {"id": user["id"], "name": user["name"], "email": user["email"]}},
            {"Set-Cookie": self.set_session_cookie(token, SESSION_SECONDS)},
        )

    def logout(self) -> None:
        raw_cookie = self.headers.get("Cookie", "")
        jar = cookies.SimpleCookie()
        try:
            jar.load(raw_cookie)
        except cookies.CookieError:
            jar = cookies.SimpleCookie()
        morsel = jar.get(COOKIE_NAME)
        if morsel is not None:
            token_hash = hashlib.sha256(morsel.value.encode("ascii", "ignore")).digest()
            with connect_db() as db:
                db.execute("DELETE FROM sessions WHERE token_hash = ?", (token_hash,))
        self.send_json(200, {"ok": True}, {"Set-Cookie": self.set_session_cookie("", 0)})

    def find_user(self, data: dict[str, object]) -> None:
        user = self.require_user()
        if user is None:
            return
        email = data.get("email")
        if not isinstance(email, str) or not EMAIL_RE.fullmatch(email.strip()):
            self.send_error_json(400, "Enter the email address used for the other account.")
            return
        with connect_db() as db:
            peer = db.execute(
                "SELECT id, name, email FROM users WHERE email = ? COLLATE NOCASE AND id != ?",
                (email.strip(), user["id"]),
            ).fetchone()
        if peer is None:
            self.send_error_json(404, "No account found for that email. Ask them to sign up first.")
            return
        self.send_json(200, {"user": dict(peer)})

    def send_message(self, data: dict[str, object]) -> None:
        user = self.require_user()
        if user is None:
            return
        try:
            peer_id = int(data.get("to", 0))
        except (TypeError, ValueError):
            self.send_error_json(400, "Choose a valid recipient.")
            return
        body = data.get("body")
        if not isinstance(body, str) or not body.strip() or len(body) > 2000:
            self.send_error_json(400, "Message must be between 1 and 2,000 characters.")
            return
        if peer_id < 1 or peer_id == user["id"]:
            self.send_error_json(400, "Choose another account to message.")
            return
        with connect_db() as db:
            peer = db.execute("SELECT id FROM users WHERE id = ?", (peer_id,)).fetchone()
            if peer is None:
                self.send_error_json(404, "That account could not be found.")
                return
            cursor = db.execute(
                "INSERT INTO messages(sender_id, recipient_id, body, created_at) VALUES (?, ?, ?, ?)",
                (user["id"], peer_id, body.strip(), int(time.time())),
            )
            message_id = cursor.lastrowid
        self.send_json(201, {"id": message_id})


def main() -> None:
    initialize_db()
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"Threadline is listening at http://{HOST}:{PORT}")
    if HOST == "127.0.0.1":
        print("Local only. To let friends connect, deploy behind HTTPS on a public host.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping Threadline.")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
