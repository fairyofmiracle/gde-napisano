"""Блок B: уведомления и диалог веб-сессии доступны только браузеру, которому сессия принадлежит."""
from __future__ import annotations

from fastapi.testclient import TestClient

from app.main import create_app
from app.websession import COOKIE
from tests.test_dialog import svc  # noqa: F401

TOKEN = "binding-admin-token-12345"
Q = "Сколько суточных положено в командировке по России в выходной день?"


def _client(svc, ip="203.0.113.7"):  # noqa: F811
    return TestClient(create_app(services=svc), client=(ip, 50000))


def _answered_ticket(svc, sid):  # noqa: F811
    esc = svc.escalations.create(Q, "not_found", session_id=sid)["id"]
    svc.escalations.answer(esc, "ОТВЕТ: 700 рублей.", expert="кач")
    return esc


def test_first_request_binds_session_and_sets_httponly_cookie(svc):  # noqa: F811
    with _client(svc) as owner:
        r = owner.get("/api/session/web-own-1/notifications")
        assert r.status_code == 200 and r.json() == {"items": []}
        sc = r.headers.get("set-cookie", "")
        assert sc.startswith(f"{COOKIE}=") and "httponly" in sc.lower() and "samesite=lax" in sc.lower()
        assert "secure" not in sc.lower()  # по http Secure не ставится, иначе cookie не сохранится
        # ключ в базе только в виде хэша
        token = owner.cookies.get(COOKIE)
        row = svc.db.query("SELECT key_hash FROM web_session_keys WHERE session_id='web-own-1'")[0]
        assert token and token not in row["key_hash"]


def test_foreign_browser_gets_nothing(svc):  # noqa: F811
    with _client(svc) as owner, _client(svc, ip="198.51.100.9") as thief:
        owner.get("/api/session/web-own-2/notifications")  # сессия привязана к браузеру владельца
        esc = _answered_ticket(svc, "web-own-2")
        # чужой браузер (без cookie или с другим ключом) не видит ответ и не «съедает» его
        assert thief.get("/api/session/web-own-2/notifications").json() == {"items": []}
        thief.cookies.set(COOKIE, "forged-key-value")
        assert thief.get("/api/session/web-own-2/notifications").json() == {"items": []}
        assert svc.escalations.get(esc)["notified_at"] is None
        items = owner.get("/api/session/web-own-2/notifications").json()["items"]
        assert [i["id"] for i in items] == [esc]
        # чат и передача в службу качества от имени чужой сессии — 403
        assert thief.post("/api/chat", json={"question": "А кому его отправляют?",
                                             "session_id": "web-own-2"}).status_code == 403
        assert thief.post("/api/chat/stream", json={"question": "А кому его отправляют?",
                                                    "session_id": "web-own-2"}).status_code == 403
        assert thief.post("/api/escalate", json={"answer_id": "a" * 32, "session_id": "web-own-2"}).status_code == 403


def test_legacy_session_keeps_pending_answer(svc):  # noqa: F811
    """Сессия старого пользователя (без cookie, без привязки) привязывается при первом заходе из его браузера,
    ожидающий ответ доходит."""
    esc = _answered_ticket(svc, "web-legacy-1")
    assert not svc.websessions.bound("web-legacy-1")
    with _client(svc) as old_user:
        items = old_user.get("/api/session/web-legacy-1/notifications").json()["items"]
        assert [i["id"] for i in items] == [esc] and old_user.cookies.get(COOKIE)
    assert svc.websessions.bound("web-legacy-1")


def test_one_cookie_many_sessions_and_chat_binding(svc):  # noqa: F811
    with _client(svc) as c:
        a = c.post("/api/chat", json={"question": Q, "session_id": "web-many-1"})
        assert a.status_code == 200
        tok = c.cookies.get(COOKIE)
        b = c.post("/api/chat", json={"question": Q, "session_id": "web-many-2"})  # «новый диалог» в том же браузере
        assert b.status_code == 200 and c.cookies.get(COOKIE) == tok
        assert svc.websessions.owns("web-many-1", tok) and svc.websessions.owns("web-many-2", tok)


def test_escalate_foreign_answer_rejected(svc):  # noqa: F811
    with _client(svc) as owner, _client(svc, ip="198.51.100.10") as other:
        ans = owner.post("/api/chat", json={"question": Q, "session_id": "web-esc-1"}).json()
        r = other.post("/api/escalate", json={"answer_id": ans["answer_id"], "session_id": "web-esc-other"})
        assert r.status_code == 404  # ответ из чужой сессии от своего имени не передать
        r2 = owner.post("/api/escalate", json={"answer_id": ans["answer_id"], "session_id": "web-esc-1"})
        assert r2.status_code == 200


def test_telegram_sessions_only_for_bot(svc):  # noqa: F811
    svc.settings.admin_token = TOKEN
    with _client(svc) as web:
        assert web.post("/api/chat", json={"question": Q, "session_id": "tg-123456"}).status_code == 403
        assert web.post("/api/chat", json={"question": Q, "session_id": "tg-123456"},
                        headers={"X-Admin-Token": "wrong-token-xxxxxxxxxx"}).status_code == 403
        assert web.post("/api/chat", json={"question": Q, "session_id": "tg-123456"},
                        headers={"X-Admin-Token": TOKEN}).status_code == 200
        assert web.get("/api/session/tg-123456/notifications").json() == {"items": []}
        # уведомления Telegram — только через операторский API с токеном
        assert web.get("/api/operator/notifications/pending?channel=tg").status_code == 401
    with _client(svc, ip="127.0.0.1") as local_bot:  # бот на этой же машине
        assert local_bot.post("/api/chat", json={"question": Q, "session_id": "tg-123456"}).status_code == 200


def test_operator_endpoints_require_token_and_lock_bruteforce(svc):  # noqa: F811
    svc.settings.admin_token = TOKEN
    paths = ("/api/operator/escalations", "/api/operator/similar", "/api/operator/faq",
             "/api/operator/notifications/pending", "/api/admin/analytics", "/api/operator/mail")
    with _client(svc) as c:
        for path in paths:
            assert c.get(path).status_code == 401, path  # без токена
        codes = [c.get(paths[0], headers={"X-Admin-Token": "x" * 30}).status_code for _ in range(8)]
        assert codes[0] == 401 and codes[-1] == 429  # подбор токена блокирует адрес
        assert c.get(paths[0], headers={"X-Admin-Token": TOKEN}).status_code == 429  # даже верный — до конца блокировки
    with _client(svc, ip="192.0.2.44") as ok:
        assert ok.get(paths[0], headers={"X-Admin-Token": TOKEN}).status_code == 200


def test_notifications_rate_limited(svc):  # noqa: F811
    svc.settings.notify_rate_limit_per_minute = 3
    with _client(svc) as c:
        codes = [c.get("/api/session/web-rl-1/notifications").status_code for _ in range(5)]
        assert codes[:3] == [200, 200, 200] and 429 in codes[3:]
