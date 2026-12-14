"""Блок E: предварительные пункты уходят в поток до реранкера, один раз за вопрос, без оценки."""
from __future__ import annotations

from app import progress
from tests.test_dialog import svc  # noqa: F401

Q = "Сколько суточных положено в командировке по России?"


def _ask(svc, q=Q):  # noqa: F811
    events: list[dict] = []
    with progress.listening(events.append):
        svc.assistant.ask(q, session_id="web-early-1")
    return events


def test_candidates_come_before_evidence_once_and_unscored(svc):  # noqa: F811
    ev = _ask(svc)
    kinds = [e["type"] for e in ev]
    assert kinds.count("candidates") == 1
    assert "evidence" in kinds and kinds.index("candidates") < kinds.index("evidence")
    cand = next(e for e in ev if e["type"] == "candidates")
    assert 1 <= len(cand["items"]) <= 3
    for it in cand["items"]:
        assert it["ref"] and it["clause_no"] and "score" not in it and len(it["quote"]) <= 190


def test_switched_off_and_no_listener(svc):  # noqa: F811
    svc.settings.preview_candidates = False
    assert not [e for e in _ask(svc) if e["type"] == "candidates"]
    svc.settings.preview_candidates = True
    svc.assistant.ask(Q, session_id="web-early-2")  # без обработчика событий — как раньше, без ошибок


def test_emit_once_per_scope():
    got: list[dict] = []
    with progress.listening(got.append):
        assert progress.emit_once("candidates", items=[1])
        assert not progress.emit_once("candidates", items=[2])
        with progress.scoped("ДИБ"):
            assert progress.emit_once("candidates", items=[3])
    assert [e.get("scope") for e in got] == [None, "ДИБ"]
    assert not progress.emit_once("candidates", items=[4])  # вне обработчика ничего не уходит
