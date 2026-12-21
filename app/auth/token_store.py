"""SQLite store. Backend tokens are Fernet-encrypted; MCP tokens are stored only as SHA-256."""
import hashlib
import json
import os
import sqlite3
import threading
import time
from typing import Any

from cryptography.fernet import Fernet

from app.auth.backend_login import BackendTokens

SCHEMA = """
CREATE TABLE IF NOT EXISTS clients (client_id TEXT PRIMARY KEY, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS pending (id TEXT PRIMARY KEY, data TEXT NOT NULL, expires REAL NOT NULL);
CREATE TABLE IF NOT EXISTS codes (code TEXT PRIMARY KEY, data TEXT NOT NULL, session_id TEXT NOT NULL,
  expires REAL NOT NULL);
CREATE TABLE IF NOT EXISTS tokens (hash TEXT PRIMARY KEY, kind TEXT NOT NULL, client_id TEXT NOT NULL,
  scopes TEXT NOT NULL, expires REAL, session_id TEXT NOT NULL, family TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sessions (session_id TEXT PRIMARY KEY, blob BLOB NOT NULL,
  username TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS confirmations (id TEXT PRIMARY KEY, username TEXT NOT NULL,
  data TEXT NOT NULL, expires REAL NOT NULL);
CREATE TABLE IF NOT EXISTS audit (ts REAL NOT NULL, username TEXT NOT NULL, tool TEXT NOT NULL,
  params TEXT NOT NULL, result TEXT NOT NULL);
"""


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class TokenStore:
    def __init__(self, path: str, encryption_key: str):
        if not encryption_key:
            raise RuntimeError("TOKEN_ENCRYPTION_KEY is required")
        self._fernet = Fernet(encryption_key.encode())
        if os.path.dirname(path):
            os.makedirs(os.path.dirname(path), exist_ok=True)
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._lock = threading.Lock()
        with self._lock:
            self._db.executescript(SCHEMA)

    def _exec(self, sql: str, args: tuple = ()) -> list[tuple]:
        with self._lock:
            cur = self._db.execute(sql, args)
            rows = cur.fetchall()
            self._db.commit()
            return rows

    # clients
    def save_client(self, client_id: str, data: dict[str, Any]) -> None:
        self._exec("INSERT OR REPLACE INTO clients VALUES (?,?)", (client_id, json.dumps(data)))

    def get_client(self, client_id: str) -> dict[str, Any] | None:
        rows = self._exec("SELECT data FROM clients WHERE client_id=?", (client_id,))
        return json.loads(rows[0][0]) if rows else None

    # pending authorize requests
    def save_pending(self, pid: str, data: dict[str, Any], ttl: float) -> None:
        self._exec("DELETE FROM pending WHERE expires<?", (time.time(),))
        self._exec("INSERT INTO pending VALUES (?,?,?)", (pid, json.dumps(data), time.time() + ttl))

    def get_pending(self, pid: str) -> dict[str, Any] | None:
        rows = self._exec("SELECT data FROM pending WHERE id=? AND expires>?", (pid, time.time()))
        return json.loads(rows[0][0]) if rows else None

    def pop_pending(self, pid: str) -> dict[str, Any] | None:
        data = self.get_pending(pid)
        self._exec("DELETE FROM pending WHERE id=?", (pid,))
        return data

    # sessions (backend tokens)
    def save_session(self, session_id: str, tokens: BackendTokens) -> None:
        blob = self._fernet.encrypt(json.dumps(tokens.__dict__).encode())
        self._exec("INSERT OR REPLACE INTO sessions VALUES (?,?,?)",
                   (session_id, blob, tokens.username))

    def get_session(self, session_id: str) -> BackendTokens | None:
        rows = self._exec("SELECT blob FROM sessions WHERE session_id=?", (session_id,))
        if not rows:
            return None
        return BackendTokens(**json.loads(self._fernet.decrypt(rows[0][0])))

    def delete_session(self, session_id: str) -> None:
        self._exec("DELETE FROM tokens WHERE session_id=?", (session_id,))
        self._exec("DELETE FROM sessions WHERE session_id=?", (session_id,))

    # authorization codes (single use)
    def save_code(self, code: str, data: dict[str, Any], session_id: str, ttl: float) -> None:
        self._exec("INSERT INTO codes VALUES (?,?,?,?)",
                   (token_hash(code), json.dumps(data), session_id, time.time() + ttl))

    def get_code(self, code: str) -> tuple[dict[str, Any], str] | None:
        rows = self._exec("SELECT data, session_id FROM codes WHERE code=? AND expires>?",
                          (token_hash(code), time.time()))
        return (json.loads(rows[0][0]), rows[0][1]) if rows else None

    def delete_code(self, code: str) -> None:
        self._exec("DELETE FROM codes WHERE code=?", (token_hash(code),))

    # MCP tokens
    def save_token(self, token: str, kind: str, client_id: str, scopes: list[str],
                   expires: float | None, session_id: str, family: str) -> None:
        self._exec("INSERT INTO tokens VALUES (?,?,?,?,?,?,?)",
                   (token_hash(token), kind, client_id, json.dumps(scopes), expires,
                    session_id, family))

    def get_token(self, token: str, kind: str) -> dict[str, Any] | None:
        rows = self._exec(
            "SELECT client_id, scopes, expires, session_id, family FROM tokens "
            "WHERE hash=? AND kind=?", (token_hash(token), kind))
        if not rows:
            return None
        cid, scopes, expires, sid, family = rows[0]
        if expires is not None and expires < time.time():
            return None
        return {"client_id": cid, "scopes": json.loads(scopes), "expires": expires,
                "session_id": sid, "family": family}

    def delete_token(self, token: str) -> None:
        self._exec("DELETE FROM tokens WHERE hash=?", (token_hash(token),))

    def delete_family(self, family: str) -> None:
        self._exec("DELETE FROM tokens WHERE family=?", (family,))

    # write confirmations (single use, bound to the user who prepared them)
    def save_confirmation(self, cid: str, username: str, data: dict[str, Any], ttl: float) -> None:
        self._exec("DELETE FROM confirmations WHERE expires<?", (time.time(),))
        self._exec("INSERT INTO confirmations VALUES (?,?,?,?)",
                   (cid, username, json.dumps(data), time.time() + ttl))

    def take_confirmation(self, cid: str, username: str) -> dict[str, Any] | None:
        """Atomically consumes a confirmation. Another user's attempt does not consume it."""
        with self._lock:
            row = self._db.execute(
                "SELECT data FROM confirmations WHERE id=? AND username=? AND expires>?",
                (cid, username, time.time())).fetchone()
            if row is None:
                return None
            self._db.execute("DELETE FROM confirmations WHERE id=?", (cid,))
            self._db.commit()
            return json.loads(row[0])

    def audit(self, username: str, tool: str, params: dict[str, Any], result: str) -> None:
        self._exec("INSERT INTO audit VALUES (?,?,?,?,?)",
                   (time.time(), username, tool, json.dumps(params, ensure_ascii=False), result))
