"""Local authentication for GOVEASE_AUTH_MODE=local (development, when Cognito cannot be used).

Same behaviour the portals get from Cognito, enforced on the server:
- passwords are stored only as salted scrypt hashes (n=2**14, r=8, p=1) and checked in constant time;
  the password policy matches the user pool (8+ characters, upper, lower, digit, symbol);
- account status: UNCONFIRMED until the email code is entered, CONFIRMED, FORCE_CHANGE_PASSWORD for
  temporary passwords (must be changed at the first sign-in, expire after 7 days), DISABLED;
- after 5 failed sign-ins an account is locked for 15 minutes; unknown and wrong passwords get the same
  answer, so accounts cannot be enumerated;
- access tokens (1 hour) and refresh tokens (8 hours) are random opaque values; only their SHA-256 is
  stored, and sign-out revokes them all;
- verification and reset codes are random 6-digit values valid for 15 minutes, stored hashed, and written
  to the local outbox file (the stand-in for email in development).
The GovEase role is not stored here: it comes from the user profile in the repository, as with Cognito.
"""
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from . import config
from .common import NotConfigured

ACCESS_SECONDS = 3600
REFRESH_SECONDS = 8 * 3600
CHALLENGE_SECONDS = 600
CODE_SECONDS = 15 * 60
TEMP_PASSWORD_DAYS = 7
MAX_FAILED = 5
LOCK_SECONDS = 15 * 60
SCRYPT = {"n": 2 ** 14, "r": 8, "p": 1, "dklen": 32}
_EMAIL = re.compile(r"^[^@\s]{1,64}@[A-Za-z0-9.-]{1,253}\.[A-Za-z]{2,}$")


class AuthError(Exception):
    """code is one of: account_exists, weak_password, invalid_input, bad_code, expired_code,
    invalid_credentials, not_confirmed, disabled, locked, session_expired, not_found."""

    def __init__(self, code: str, message: str = ""):
        super().__init__(message or code)
        self.code = code


# ---- helpers -----------------------------------------------------------------------------------------
def _now() -> int:
    return int(time.time())


def _iso(ts: int) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def password_problems(password: str) -> list:
    p = password or ""
    return [name for name, ok in (("length", len(p) >= 8), ("upper", re.search(r"[A-Z]", p)),
                                  ("lower", re.search(r"[a-z]", p)), ("digit", re.search(r"[0-9]", p)),
                                  ("symbol", re.search(r"[^A-Za-z0-9]", p)), ("max", len(p) <= 256)) if not ok]


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, **SCRYPT)
    return "scrypt${n}${r}${p}${salt}${hash}".format(salt=base64.b64encode(salt).decode(),
                                                     hash=base64.b64encode(digest).decode(), **SCRYPT)


def check_password(password: str, stored: str) -> bool:
    try:
        _, n, r, p, salt, digest = stored.split("$")
        expected = base64.b64decode(digest)
        actual = hashlib.scrypt((password or "").encode("utf-8"), salt=base64.b64decode(salt), n=int(n), r=int(r),
                                p=int(p), dklen=len(expected))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(actual, expected)


_DUMMY_HASH = None


def _dummy_hash() -> str:
    global _DUMMY_HASH
    if _DUMMY_HASH is None:
        _DUMMY_HASH = hash_password(secrets.token_urlsafe(16))
    return _DUMMY_HASH


def _token_hash(token: str) -> str:
    return hashlib.sha256(str(token).encode("utf-8")).hexdigest()


def temporary_password(length: int = 16) -> str:
    import string
    pools = (string.ascii_uppercase, string.ascii_lowercase, string.digits, "!@#$%^&*-_=+?")
    chars = [secrets.choice(p) for p in pools] + [secrets.choice("".join(pools)) for _ in range(length - 4)]
    secrets.SystemRandom().shuffle(chars)
    return "".join(chars)


# ---- storage -------------------------------------------------------------------------------------------
def _db():
    if config.auth_mode() != "local":
        raise NotConfigured("Local authentication is used only with GOVEASE_AUTH_MODE=local")
    from . import repository
    store = repository.local_store()
    if not store.initialized():
        raise NotConfigured("The local database is not initialized. Run: python scripts/init_local_db.py")
    conn = store._conn()
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS auth_users (
            user_id TEXT PRIMARY KEY, username TEXT NOT NULL UNIQUE, email TEXT NOT NULL,
            email_verified INTEGER NOT NULL DEFAULT 0, attributes TEXT NOT NULL DEFAULT '{}',
            password_hash TEXT NOT NULL, status TEXT NOT NULL, temp_expires_at INTEGER,
            failed_attempts INTEGER NOT NULL DEFAULT 0, locked_until INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL, password_changed_at TEXT);
        CREATE TABLE IF NOT EXISTS auth_tokens (
            token_hash TEXT PRIMARY KEY, user_id TEXT NOT NULL, kind TEXT NOT NULL, expires_at INTEGER NOT NULL,
            created_at INTEGER NOT NULL, revoked INTEGER NOT NULL DEFAULT 0);
        CREATE INDEX IF NOT EXISTS auth_tokens_user ON auth_tokens (user_id);
        CREATE TABLE IF NOT EXISTS auth_codes (
            username TEXT NOT NULL, purpose TEXT NOT NULL, code_hash TEXT NOT NULL, expires_at INTEGER NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (username, purpose));
    """)
    return conn


def outbox_path() -> Path:
    return Path(config.local_dir()) / "outbox.log"


def _send(email: str, subject: str, body: str) -> None:
    """Development stand-in for email: one line per message in the local outbox file."""
    path = outbox_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps({"at": _iso(_now()), "to": email, "subject": subject, "body": body}) + "\n")
    if os.name != "nt":
        os.chmod(path, 0o600)


def _user(conn, username: str):
    row = conn.execute("SELECT user_id, username, email, email_verified, attributes, password_hash, status, "
                       "temp_expires_at, failed_attempts, locked_until FROM auth_users WHERE username=?",
                       (str(username or "").strip().lower(),)).fetchone()
    if not row:
        return None
    keys = ("user_id", "username", "email", "email_verified", "attributes", "password_hash", "status",
            "temp_expires_at", "failed_attempts", "locked_until")
    user = dict(zip(keys, row))
    user["attributes"] = json.loads(user["attributes"])
    return user


def _issue(conn, user_id: str) -> dict:
    access, refresh, now = secrets.token_urlsafe(32), secrets.token_urlsafe(32), _now()
    conn.executemany("INSERT INTO auth_tokens (token_hash, user_id, kind, expires_at, created_at) VALUES (?,?,?,?,?)",
                     [(_token_hash(access), user_id, "ACCESS", now + ACCESS_SECONDS, now),
                      (_token_hash(refresh), user_id, "REFRESH", now + REFRESH_SECONDS, now)])
    return {"AccessToken": access, "RefreshToken": refresh, "ExpiresIn": ACCESS_SECONDS, "TokenType": "Bearer"}


def _new_code(conn, username: str, purpose: str) -> str:
    code = f"{secrets.randbelow(10 ** 6):06d}"
    conn.execute("INSERT OR REPLACE INTO auth_codes (username, purpose, code_hash, expires_at, attempts) "
                 "VALUES (?,?,?,?,0)", (username, purpose, _token_hash(code), _now() + CODE_SECONDS))
    return code


def _use_code(conn, username: str, purpose: str, code: str) -> None:
    row = conn.execute("SELECT code_hash, expires_at, attempts FROM auth_codes WHERE username=? AND purpose=?",
                       (username, purpose)).fetchone()
    if not row:
        raise AuthError("bad_code")
    code_hash, expires_at, attempts = row
    if expires_at < _now() or attempts >= 5:
        conn.execute("DELETE FROM auth_codes WHERE username=? AND purpose=?", (username, purpose))
        raise AuthError("expired_code")
    if not hmac.compare_digest(code_hash, _token_hash(str(code or "").strip())):
        conn.execute("UPDATE auth_codes SET attempts = attempts + 1 WHERE username=? AND purpose=?", (username, purpose))
        raise AuthError("bad_code")
    conn.execute("DELETE FROM auth_codes WHERE username=? AND purpose=?", (username, purpose))


def _check_new_password(password: str) -> None:
    if password_problems(password):
        raise AuthError("weak_password", "The password does not meet the policy")


# ---- operations ------------------------------------------------------------------------------------------
def sign_up(email: str, password: str, attributes: dict | None = None) -> dict:
    username = str(email or "").strip().lower()
    if not _EMAIL.match(username):
        raise AuthError("invalid_input", "Enter a valid email address")
    _check_new_password(password)
    conn = _db()
    if _user(conn, username):
        raise AuthError("account_exists")
    ts = _iso(_now())
    user_id = f"local-{uuid.uuid4()}"
    attrs = {k: str(v) for k, v in (attributes or {}).items() if v not in (None, "") and k not in ("sub", "email")}
    conn.execute("INSERT INTO auth_users (user_id, username, email, email_verified, attributes, password_hash, status, "
                 "created_at, updated_at, password_changed_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                 (user_id, username, username, 0, json.dumps(attrs), hash_password(password), "UNCONFIRMED", ts, ts, ts))
    code = _new_code(conn, username, "VERIFY")
    _send(username, "GovEase verification code", f"Your GovEase verification code is {code}. It expires in 15 minutes.")
    return {"user_id": user_id, "confirmed": False, "delivery": "LOCAL_OUTBOX", "destination": str(outbox_path())}


def confirm_sign_up(email: str, code: str) -> None:
    conn, username = _db(), str(email or "").strip().lower()
    user = _user(conn, username)
    if not user:
        raise AuthError("bad_code")
    if user["status"] != "UNCONFIRMED":
        raise AuthError("already_verified")
    _use_code(conn, username, "VERIFY", code)
    conn.execute("UPDATE auth_users SET status='CONFIRMED', email_verified=1, updated_at=? WHERE username=?",
                 (_iso(_now()), username))


def resend_code(email: str) -> None:
    conn, username = _db(), str(email or "").strip().lower()
    user = _user(conn, username)
    if user and user["status"] == "UNCONFIRMED":  # same answer either way
        code = _new_code(conn, username, "VERIFY")
        _send(username, "GovEase verification code", f"Your GovEase verification code is {code}.")


def sign_in(username: str, password: str) -> dict:
    """Returns {"tokens": ...} or {"challenge": "NEW_PASSWORD_REQUIRED", "session": ...}."""
    conn, name, now = _db(), str(username or "").strip().lower(), _now()
    user = _user(conn, name)
    if not user:
        check_password(password, _dummy_hash())  # same work as for a real account
        raise AuthError("invalid_credentials")
    if user["locked_until"] > now:
        raise AuthError("locked", "Too many failed sign-ins. Try again later")
    if not check_password(password, user["password_hash"]):
        failed = user["failed_attempts"] + 1
        locked = now + LOCK_SECONDS if failed >= MAX_FAILED else 0
        conn.execute("UPDATE auth_users SET failed_attempts=?, locked_until=? WHERE user_id=?",
                     (0 if locked else failed, locked, user["user_id"]))
        raise AuthError("invalid_credentials")
    conn.execute("UPDATE auth_users SET failed_attempts=0, locked_until=0 WHERE user_id=?", (user["user_id"],))
    if user["status"] == "DISABLED":
        raise AuthError("disabled")
    if user["status"] == "UNCONFIRMED":
        raise AuthError("not_confirmed")
    if user["status"] == "FORCE_CHANGE_PASSWORD":
        if user["temp_expires_at"] and user["temp_expires_at"] < now:
            raise AuthError("invalid_credentials", "The temporary password has expired. Ask an administrator")
        session = secrets.token_urlsafe(32)
        conn.execute("INSERT INTO auth_tokens (token_hash, user_id, kind, expires_at, created_at) VALUES (?,?,?,?,?)",
                     (_token_hash(session), user["user_id"], "CHALLENGE", now + CHALLENGE_SECONDS, now))
        return {"challenge": "NEW_PASSWORD_REQUIRED", "session": session}
    return {"tokens": _issue(conn, user["user_id"])}


def _token_user(conn, token: str, kind: str):
    row = conn.execute("SELECT user_id, expires_at, revoked FROM auth_tokens WHERE token_hash=? AND kind=?",
                       (_token_hash(token), kind)).fetchone()
    if not row or row[2] or row[1] < _now():
        raise AuthError("session_expired")
    return row[0]


def respond_new_password(username: str, session: str, new_password: str) -> dict:
    conn = _db()
    user = _user(conn, username)
    user_id = _token_user(conn, session, "CHALLENGE")
    if not user or user["user_id"] != user_id or user["status"] != "FORCE_CHANGE_PASSWORD":
        raise AuthError("session_expired")
    _check_new_password(new_password)
    if check_password(new_password, user["password_hash"]):
        raise AuthError("weak_password", "Choose a password different from the temporary one")
    ts = _iso(_now())
    conn.execute("UPDATE auth_users SET password_hash=?, status='CONFIRMED', temp_expires_at=NULL, updated_at=?, "
                 "password_changed_at=? WHERE user_id=?", (hash_password(new_password), ts, ts, user_id))
    conn.execute("UPDATE auth_tokens SET revoked=1 WHERE token_hash=?", (_token_hash(session),))
    return _issue(conn, user_id)


def forgot_password(email: str) -> None:
    conn, username = _db(), str(email or "").strip().lower()
    user = _user(conn, username)
    if user and user["status"] in ("CONFIRMED", "FORCE_CHANGE_PASSWORD"):
        code = _new_code(conn, username, "RESET")
        _send(username, "GovEase password reset", f"Your GovEase password reset code is {code}. It expires in 15 minutes.")


def confirm_forgot_password(email: str, code: str, new_password: str) -> None:
    conn, username = _db(), str(email or "").strip().lower()
    user = _user(conn, username)
    if not user:
        raise AuthError("bad_code")
    _check_new_password(new_password)
    _use_code(conn, username, "RESET", code)
    ts = _iso(_now())
    conn.execute("UPDATE auth_users SET password_hash=?, status=CASE WHEN status='FORCE_CHANGE_PASSWORD' THEN "
                 "'CONFIRMED' ELSE status END, failed_attempts=0, locked_until=0, updated_at=?, password_changed_at=? "
                 "WHERE user_id=?", (hash_password(new_password), ts, ts, user["user_id"]))
    conn.execute("UPDATE auth_tokens SET revoked=1 WHERE user_id=?", (user["user_id"],))


def refresh(refresh_token: str) -> dict:
    conn = _db()
    user_id = _token_user(conn, refresh_token, "REFRESH")
    status = conn.execute("SELECT status FROM auth_users WHERE user_id=?", (user_id,)).fetchone()
    if not status or status[0] != "CONFIRMED":
        raise AuthError("session_expired")
    access, now = secrets.token_urlsafe(32), _now()
    conn.execute("INSERT INTO auth_tokens (token_hash, user_id, kind, expires_at, created_at) VALUES (?,?,?,?,?)",
                 (_token_hash(access), user_id, "ACCESS", now + ACCESS_SECONDS, now))
    return {"AccessToken": access, "ExpiresIn": ACCESS_SECONDS, "TokenType": "Bearer"}


def sign_out(access_token: str) -> None:
    conn = _db()
    try:
        user_id = _token_user(conn, access_token, "ACCESS")
    except AuthError:
        return
    conn.execute("UPDATE auth_tokens SET revoked=1 WHERE user_id=?", (user_id,))


def verify(access_token: str) -> dict:
    """The signed-in user for a valid access token: {"sub", "username", "attributes"}."""
    conn = _db()
    user_id = _token_user(conn, access_token, "ACCESS")
    row = conn.execute("SELECT username, email, email_verified, attributes, status FROM auth_users WHERE user_id=?",
                       (user_id,)).fetchone()
    if not row or row[4] not in ("CONFIRMED",):
        raise AuthError("session_expired")
    attrs = {**json.loads(row[3]), "sub": user_id, "email": row[1], "email_verified": "true" if row[2] else "false"}
    return {"sub": user_id, "username": row[0], "attributes": attrs}


# ---- administration (operators and the Administration Portal) ------------------------------------------------
def admin_create_user(email: str, name: str | None = None, temporary: str | None = None) -> dict:
    """An account with a temporary password (FORCE_CHANGE_PASSWORD) and a verified email.
    Returns {"user_id", "temporary_password"}; the caller decides how to hand it over."""
    username = str(email or "").strip().lower()
    if not _EMAIL.match(username):
        raise AuthError("invalid_input", "Enter a valid email address")
    conn = _db()
    if _user(conn, username):
        raise AuthError("account_exists")
    password = temporary or temporary_password()
    _check_new_password(password)
    ts, user_id = _iso(_now()), f"local-{uuid.uuid4()}"
    conn.execute("INSERT INTO auth_users (user_id, username, email, email_verified, attributes, password_hash, status, "
                 "temp_expires_at, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                 (user_id, username, username, 1, json.dumps({"name": name} if name else {}), hash_password(password),
                  "FORCE_CHANGE_PASSWORD", _now() + TEMP_PASSWORD_DAYS * 86400, ts, ts))
    return {"user_id": user_id, "temporary_password": password}


def set_enabled(email: str, enabled: bool) -> None:
    conn, username = _db(), str(email or "").strip().lower()
    user = _user(conn, username)
    if not user:
        raise AuthError("not_found")
    if enabled and user["status"] == "DISABLED":
        conn.execute("UPDATE auth_users SET status='CONFIRMED', updated_at=? WHERE user_id=?",
                     (_iso(_now()), user["user_id"]))
    elif not enabled:
        conn.execute("UPDATE auth_users SET status='DISABLED', updated_at=? WHERE user_id=?",
                     (_iso(_now()), user["user_id"]))
        conn.execute("UPDATE auth_tokens SET revoked=1 WHERE user_id=?", (user["user_id"],))


def find_user(email: str):
    """Public fields only (no hash)."""
    user = _user(_db(), email)
    if not user:
        return None
    return {k: user[k] for k in ("user_id", "username", "email", "status")} | {
        "email_verified": bool(user["email_verified"]), "name": user["attributes"].get("name")}


def list_users() -> list:
    """Usernames and statuses for operators. Never returns hashes, codes or tokens."""
    rows = _db().execute("SELECT user_id, username, status, email_verified, locked_until, created_at "
                         "FROM auth_users ORDER BY username").fetchall()
    return [{"user_id": r[0], "username": r[1], "status": r[2], "email_verified": bool(r[3]),
             "locked": r[4] > _now(), "created_at": r[5]} for r in rows]
