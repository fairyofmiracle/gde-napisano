"""Блок D: панель эксперта считает только то, что есть в базе, и закрыта токеном."""
from __future__ import annotations

from fastapi.testclient import TestClient

from app import expert_stats
from app.main import create_app
from tests.test_dialog import svc  # noqa: F401

TOKEN = "stats-admin-token-12345678"
Q = "Сколько суточных положено в командировке по России в выходной день?"


def test_empty_base_has_no_invented_numbers(svc):  # noqa: F811
    d = expert_stats.build(svc.db, svc.settings, svc.escalations, days=30)
    assert d["questions"]["total"] == 0 and d["questions"]["share"]["confident"] == 0.0
    assert d["escalations"]["total"] == 0 and d["escalations"]["expert_hours"]["median"] is None
    assert d["bot_latency_ms"]["n"] == 0 and d["data_since"]["answers"] is None
    assert d["frequent_questions"] == [] and d["gap_topics"] == [] and d["similar_open"] == []


def test_counts_follow_real_records_and_skip_test_sessions(svc):  # noqa: F811
    a = svc.assistant.ask(Q, session_id="web-real-1")
    svc.assistant.ask(Q, session_id="web-real-2")
    svc.assistant.ask(Q, session_id="tg-5551")
    svc.assistant.ask(Q, session_id="web-tricktest-x-1")  # прогон проверок — не считается
    d = expert_stats.build(svc.db, svc.settings, svc.escalations, days=30)
    assert d["questions"]["total"] == 3
    assert d["questions"]["by_channel"] == {"web": 2, "telegram": 1}
    with_tests = expert_stats.build(svc.db, svc.settings, svc.escalations, days=30, include_tests=True)
    assert with_tests["questions"]["total"] == 4
    # одинаковый вопрос три раза — в частых вопросах
    assert d["frequent_questions"] and d["frequent_questions"][0]["count"] == 3
    # заявки: созданы при «нет ответа»; ответ эксперта закрывает их, время ответа считается
    n_esc = d["escalations"]["total"]
    assert n_esc == sum(d["escalations"]["by_status"].values())
    if a.get("escalation"):
        svc.escalations.answer(a["escalation"]["id"], "ОТВЕТ: 700 рублей.", expert="кач")
        d2 = expert_stats.build(svc.db, svc.settings, svc.escalations, days=30)
        assert d2["escalations"]["by_status"].get("answered", 0) >= 1
        assert d2["escalations"]["expert_hours"]["n"] == 1
        assert d2["escalations"]["closed_by_similar"] == d2["escalations"]["by_status"].get("answered", 0) - 1
        assert d2["data_since"]["similar_logging_started"]


def test_stats_api_requires_admin_and_page_served(svc):  # noqa: F811
    svc.settings.admin_token = TOKEN
    with TestClient(create_app(services=svc), client=("203.0.113.50", 5000)) as c:
        assert c.get("/api/operator/stats").status_code == 401
        r = c.get("/api/operator/stats?days=7", headers={"X-Admin-Token": TOKEN})
        assert r.status_code == 200 and r.json()["period_days"] == 7
        page = c.get("/stats")
        assert page.status_code == 200 and "панель эксперта" in page.text
        assert page.headers["cache-control"] == "no-store"
