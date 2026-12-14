"""Привязка веб-сессии к браузеру.

Веб-чат сам придумывает session_id (web-<uuid>) и хранит его в localStorage. Раньше этого было достаточно,
чтобы читать уведомления и продолжать диалог чужой сессии: кто знал id, тот и получал ответ эксперта.

Теперь сервер выдаёт браузеру секретный ключ в httpOnly cookie (JavaScript его не видит) и запоминает,
какой ключ владеет какой сессией (в базе хранится только SHA-256 ключа). Первый запрос с новым session_id
привязывает его к ключу браузера; дальше сессией пользуется только этот браузер. Чужой session_id:
уведомления пустые, чат и передача в службу качества отвечают 403 (веб-чат тогда заводит новую сессию).

Миграция: у прежних пользователей cookie ещё нет, их сессии привязываются при первом запросе из их браузера
(ожидающие ответы службы качества не теряются).
"""
from __future__ import annotations

import hashlib
import hmac
import secrets

COOKIE = "gn_key"

SCHEMA = (
    "CREATE TABLE IF NOT EXISTS web_session_keys ("
    " session_id TEXT PRIMARY KEY,"
    " key_hash TEXT NOT NULL,"
    " created_at TEXT NOT NULL DEFAULT (datetime('now')),"
    " last_seen TEXT NOT NULL DEFAULT (datetime('now')))"
)


def _hash(token: str) -> str:
    return hashlib.sha256(f"gn-web-key:{token}".encode()).hexdigest()


class WebSessions:
    def __init__(self, db) -> None:
        self.db = db
        self.db.execute(SCHEMA)

    @staticmethod
    def new_token() -> str:
        return secrets.token_urlsafe(32)

    def claim(self, session_id: str, token: str) -> bool:
        """True — сессия принадлежит этому ключу (или только что к нему привязана)."""
        if not session_id or not token:
            return False
        h = _hash(token)
        self.db.execute("INSERT OR IGNORE INTO web_session_keys(session_id, key_hash) VALUES(?, ?)", (session_id, h))
        rows = self.db.query("SELECT key_hash FROM web_session_keys WHERE session_id=?", (session_id,))
        ok = bool(rows) and hmac.compare_digest(rows[0]["key_hash"], h)
        if ok:
            self.db.execute("UPDATE web_session_keys SET last_seen=datetime('now') WHERE session_id=?", (session_id,))
        return ok

    def owns(self, session_id: str, token: str) -> bool:
        """Проверка без привязки (для чтения уведомлений)."""
        if not session_id or not token:
            return False
        rows = self.db.query("SELECT key_hash FROM web_session_keys WHERE session_id=?", (session_id,))
        return bool(rows) and hmac.compare_digest(rows[0]["key_hash"], _hash(token))

    def bound(self, session_id: str) -> bool:
        return bool(self.db.query("SELECT 1 FROM web_session_keys WHERE session_id=?", (session_id,)))
