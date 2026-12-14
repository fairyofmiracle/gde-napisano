"""Блок A: ответ эксперта закрывает надёжно похожие открытые заявки, пограничные показываются эксперту."""
from __future__ import annotations

from fastapi.testclient import TestClient

from tests.test_dialog import QUALITY, svc  # noqa: F401

TOKEN = "similar-token-long-enough-123"
Q = "Сколько суточных положено в командировке по России в выходной день?"


class Rr:
    """Реранкер-заглушка: оценка по ключевым словам пары, как настоящий отличает соседние темы."""

    def __init__(self, table):
        self.table = table

    def score(self, q, ps):
        for key, val in self.table.items():
            if key in q.lower():
                return [val for _ in ps]
        return [0.05 for _ in ps]


def _ticket(svc, q, sid):  # noqa: F811
    return svc.escalations.create(q, "not_found", session_id=sid)["id"]


def test_answer_closes_same_and_keeps_others_open(svc):  # noqa: F811
    a = _ticket(svc, Q, "web-s-1")
    same = _ticket(svc, Q, "tg-4242")
    other = _ticket(svc, "Положена ли компенсация такси в офисе в Казани?", "web-s-3")
    res = svc.escalations.answer(a, "ОТВЕТ: 700 рублей в сутки, включая выходные.", expert="кач")
    assert res["final"] and same in res["similar_closed"] and other not in res["similar_closed"]
    row = svc.escalations.get(same)
    assert row["status"] == "answered" and row["closed_by"] == a and "700" in row["expert_answer"]
    assert row["faq_id"] == res["faq_id"]
    assert svc.escalations.get(other)["status"] == "open"
    # автор закрытой заявки получает уведомление тем же форматом, в свой канал
    tg = svc.escalations.pending_notifications("tg-")
    assert [i["id"] for i in tg] == [same]
    assert tg[0]["text"].startswith("Ответ службы качества по вашему вопросу «Сколько суточных")
    assert f"ГН-{same}" in tg[0]["text"]
    assert [i["id"] for i in svc.escalations.pending_notifications("web-s-1")] == [a]


def test_borderline_is_suggested_not_closed(svc):  # noqa: F811
    a = _ticket(svc, Q, "web-b-1")
    near = _ticket(svc, "Сколько суточных положено в командировке по России в праздничный день?", "web-b-2")
    svc.faq.reranker = Rr({"праздничн": 0.45, "выходной": 0.95})
    res = svc.escalations.answer(a, "ОТВЕТ: 700 рублей в сутки.", expert="кач")
    assert near not in res["similar_closed"]
    assert near in res["similar_suggested"]
    pend = svc.escalations.similar_pending(a)
    assert [p["similar_id"] for p in pend] == [near] and pend[0]["answer"].startswith("700")
    assert svc.escalations.get(near)["status"] == "open"
    assert svc.escalations.close_with(a, near) is True
    assert svc.escalations.get(near)["closed_by"] == a
    assert svc.escalations.similar_pending(a) == []
    assert svc.escalations.close_with(a, near) is False  # второй раз не закрывается


def test_entity_mismatch_is_never_closed(svc):  # noqa: F811
    a = _ticket(svc, "Какой размер скидки на парковку в офисе в Казани?", "web-e-1")
    msk = _ticket(svc, "Какой размер скидки на парковку в офисе в Москве?", "web-e-2")
    svc.faq.reranker = Rr({"парковк": 0.99})
    res = svc.escalations.answer(a, "ОТВЕТ: 50%.", expert="кач")
    assert msk not in res["similar_closed"]
    assert svc.escalations.get(msk)["status"] == "open"


def test_autoclose_off_only_suggests(svc):  # noqa: F811
    svc.settings.similar_autoclose = False
    a = _ticket(svc, Q, "web-o-1")
    same = _ticket(svc, Q, "web-o-2")
    res = svc.escalations.answer(a, "ОТВЕТ: 700 рублей.", expert="кач")
    assert res["similar_closed"] == [] and same in res["similar_suggested"]
    assert svc.escalations.get(same)["status"] == "open"


def test_clarification_does_not_touch_similar(svc):  # noqa: F811
    a = _ticket(svc, Q, "web-c-1")
    same = _ticket(svc, Q, "web-c-2")
    res = svc.escalations.answer(a, "ВОПРОС: уточните регион?", expert="кач")
    assert res["final"] is False and svc.escalations.get(same)["status"] == "open"


def test_similar_api_requires_admin_and_works(svc):  # noqa: F811
    from app.main import create_app

    svc.settings.admin_token = TOKEN
    a = _ticket(svc, Q, "web-api-1")
    near = _ticket(svc, "Сколько суточных положено в командировке по России в праздничный день?", "web-api-2")
    svc.faq.reranker = Rr({"праздничн": 0.45, "выходной": 0.95})
    app = create_app(svc.settings, svc)
    with TestClient(app) as c:
        assert c.get(f"/api/operator/escalations/{a}/similar").status_code == 401
        assert c.get("/api/operator/similar").status_code == 401
        assert c.post(f"/api/operator/escalations/{a}/similar/{near}/close").status_code == 401
        h = {"X-Admin-Token": TOKEN}
        r = c.post(f"/api/operator/escalations/{a}/answer", headers=h,
                   json={"text": "ОТВЕТ: 700 рублей.", "expert": "кач"})
        assert r.status_code == 200 and "similar_closed" in r.json()
        rec = c.get(f"/api/operator/escalations/{a}/similar?recompute=true", headers=h)
        assert rec.status_code == 200
        allp = c.get("/api/operator/similar", headers=h).json()["items"]
        assert any(p["similar_id"] == near for p in allp)
        assert c.post(f"/api/operator/escalations/{a}/similar/{near}/dismiss", headers=h).status_code == 200
        assert svc.escalations.get(near)["status"] == "open"
        assert c.post(f"/api/operator/escalations/{a}/similar/{near}/dismiss", headers=h).status_code == 404
        assert c.post(f"/api/operator/escalations/{a}/similar/999999/close", headers=h).status_code == 404
