"""Панель эксперта: статистика по реальным данным базы за период.

Только то, что записано в базе: ответы бота (answers), заявки (escalations), разъяснения (faq), события
(events). Если метрика начала записываться позже, рядом показывается «данные с <дата>».
Служебные тестовые сессии (прогоны проверок) по умолчанию не учитываются.
"""
from __future__ import annotations

import json
import statistics
from collections import Counter
from datetime import datetime

import numpy as np

from app.memory import from_blob
from app.text import normalize

# префиксы сессий тестовых прогонов и ручных проверок; реальные — web-<uuid> и tg-<id>
TEST_PREFIXES = ("web-tricktest-", "web-e2e-", "web-livecheck-", "eval-", "test-", "t-", "e2e-", "verify-",
                 "chk-", "stream-", "ext-", "pitch-", "morning-", "jury-")
OUTCOME_GROUP = {"answer": "confident", "quote_only": "confident", "faq": "faq", "by_division": "partial",
                 "uncertain": "uncertain", "clarify": "clarify", "not_found": "not_found", "offtopic": "offtopic",
                 "refused": "offtopic"}


def _is_test(session_id: str) -> bool:
    return any((session_id or "").startswith(p) for p in TEST_PREFIXES)


def _pct(values, p: float) -> float:
    if not values:
        return 0
    v = sorted(values)
    return v[min(len(v) - 1, max(0, int(round(p * (len(v) - 1)))))]


def _ts(s: str | None):
    if not s:
        return None
    try:
        return datetime.fromisoformat(str(s).replace("T", " ")[:19])
    except ValueError:
        return None


def _clusters(items: list[tuple[str, np.ndarray]], threshold: float, limit: int) -> list[dict]:
    """Жадная кластеризация вопросов по e5: вопрос входит в первую группу с косинусом к её первому вопросу
    не ниже порога. Без внешних библиотек; на сотнях вопросов работает мгновенно."""
    groups: list[dict] = []
    for q, v in items:
        if v is None or not v.size:
            continue
        for g in groups:
            if g["vec"].size == v.size and float(g["vec"] @ v) >= threshold:
                g["questions"].append(q)
                break
        else:
            groups.append({"vec": v, "questions": [q]})
    out = [{"question": g["questions"][0], "count": len(g["questions"]),
            "examples": list(dict.fromkeys(g["questions"][1:]))[:3]} for g in groups]
    return sorted(out, key=lambda x: -x["count"])[:limit]


def build(db, settings, escalations=None, days: int = 30, include_tests: bool = False) -> dict:
    since_sql = "datetime('now', ?)" if days > 0 else "'0000-01-01'"
    p = (f"-{int(days)} days",) if days > 0 else ()
    rows = [r for r in db.query(
        f"SELECT answer_id, created_at, question, mode, outcome, latency_ms, cited, escalated, session_id, q_vec "
        f"FROM answers WHERE created_at >= {since_sql} ORDER BY created_at", p)
        if include_tests or not _is_test(r["session_id"])]
    first = db.query("SELECT MIN(created_at) AS d FROM answers")[0]["d"]
    total = len(rows)
    groups = Counter(OUTCOME_GROUP.get(r["outcome"] or r["mode"], r["outcome"] or r["mode"]) for r in rows)
    asked = total - groups.get("offtopic", 0)
    escalated = sum(1 for r in rows if r["escalated"])
    share = (lambda n: round(100.0 * n / asked, 1) if asked else 0.0)
    lat = [int(r["latency_ms"]) for r in rows if (r["outcome"] or r["mode"]) not in ("offtopic", "refused")]
    by_channel = Counter(("telegram" if (r["session_id"] or "").startswith("tg-") else
                          "web" if (r["session_id"] or "").startswith("web-") else "другое") for r in rows)

    esc_rows = [r for r in db.query(
        f"SELECT * FROM escalations WHERE created_at >= {since_sql} ORDER BY id", p)
        if include_tests or not _is_test(r["session_id"])]
    status = Counter(r["status"] for r in esc_rows)
    waits = []
    for r in esc_rows:
        a, b = _ts(r["created_at"]), _ts(r["answered_at"])
        if r["status"] == "answered" and a and b and not (r["closed_by"] if "closed_by" in r.keys() else None):
            waits.append((b - a).total_seconds() / 3600)
    closed_similar = sum(1 for r in esc_rows if ("closed_by" in r.keys() and r["closed_by"]))
    open_ages = [(datetime.utcnow() - _ts(r["created_at"])).total_seconds() / 86400
                 for r in esc_rows if r["status"] == "open" and _ts(r["created_at"])]

    # дыры в регламентах: документы, пункты которых нашлись, но не ответили (заявки), и темы заявок по e5
    gap_docs = Counter()
    for r in esc_rows:
        found = json.loads(r["found"] or "[]")
        if found:
            gap_docs[found[0].get("doc_title") or "?"] += 1
        else:
            gap_docs["(в регламентах ничего не нашлось)"] += 1
    vec_by_answer = {r["answer_id"]: from_blob(r["q_vec"]) for r in rows if r["q_vec"]}
    esc_items = []
    for r in esc_rows:
        v = vec_by_answer.get(r["answer_id"])
        if v is None and r["answer_id"]:
            got = db.query("SELECT q_vec FROM answers WHERE answer_id=?", (r["answer_id"],))
            v = from_blob(got[0]["q_vec"]) if got and got[0]["q_vec"] else None
        esc_items.append((r["question"], v))
    thr = float(getattr(settings, "stats_cluster_similarity", 0.88))
    gap_topics = _clusters(esc_items, thr, 10)
    no_vec = sum(1 for _, v in esc_items if v is None)

    # самые частые вопросы: та же кластеризация по всем вопросам периода (кроме вне базы)
    q_items = [(r["question"], from_blob(r["q_vec"]) if r["q_vec"] else None) for r in rows
               if (r["outcome"] or r["mode"]) not in ("offtopic", "refused")]
    frequent = [c for c in _clusters(q_items, thr, 10) if c["count"] > 1]
    if not frequent:  # без векторов: точное совпадение формулировки
        cnt = Counter(normalize(q) for q, _ in q_items)
        frequent = [{"question": q, "count": n, "examples": []} for q, n in cnt.most_common(10) if n > 1]

    docs, clauses = Counter(), Counter()
    for r in rows:
        for c in json.loads(r["cited"] or "[]"):
            docs[c.get("doc_title") or "?"] += 1
            clauses[(c.get("doc_title") or "?", c.get("clause_no") or "")] += 1

    faq = [{"id": r["id"], "question": r["question"], "hits": r["hits"], "last_hit_at": r["last_hit_at"],
            "created_at": r["created_at"]} for r in db.query(
        "SELECT id, question, hits, last_hit_at, created_at FROM faq WHERE active=1 ORDER BY hits DESC, id")]
    similar = escalations.similar_pending(None, 100) if escalations is not None else []
    sim_first = db.query("SELECT MIN(created_at) AS d FROM similar_escalations")[0]["d"]
    closed_first = db.query("SELECT MIN(ts) AS d FROM events WHERE kind='similar_closed'")[0]["d"]
    return {
        "period_days": days, "include_tests": include_tests,
        "data_since": {"answers": first, "similar": sim_first or closed_first,
                       "similar_logging_started": db.get_meta("similar_logging_since", "")},
        "questions": {"total": total, "asked": asked, "offtopic": groups.get("offtopic", 0),
                      "by_group": dict(groups), "by_channel": dict(by_channel), "escalated": escalated,
                      "share": {"confident": share(groups.get("confident", 0)), "faq": share(groups.get("faq", 0)),
                                "partial": share(groups.get("partial", 0) + groups.get("uncertain", 0)
                                                 + groups.get("clarify", 0)),
                                "not_found": share(groups.get("not_found", 0)), "escalated": share(escalated)}},
        "bot_latency_ms": {"median": int(_pct(lat, 0.5)), "p90": int(_pct(lat, 0.9)),
                           "avg": int(statistics.mean(lat)) if lat else 0, "n": len(lat)},
        "escalations": {"total": len(esc_rows), "by_status": dict(status), "closed_by_similar": closed_similar,
                        "expert_hours": {"median": round(_pct(waits, 0.5), 1) if waits else None,
                                         "avg": round(statistics.mean(waits), 1) if waits else None, "n": len(waits)},
                        "open_age_days": {"median": round(_pct(open_ages, 0.5), 1) if open_ages else None,
                                          "max": round(max(open_ages), 1) if open_ages else None},
                        "by_reason": dict(Counter(r["reason"] for r in esc_rows))},
        "gap_docs": [{"doc_title": d, "count": n} for d, n in gap_docs.most_common(10)],
        "gap_topics": gap_topics, "gap_topics_without_vector": no_vec,
        "frequent_questions": frequent,
        "popular_docs": [{"doc_title": d, "count": n} for d, n in docs.most_common(8)],
        "popular_clauses": [{"doc_title": d, "clause_no": c, "count": n} for (d, c), n in clauses.most_common(8)],
        "faq": faq, "faq_answers": groups.get("faq", 0),
        "similar_open": similar,
    }
