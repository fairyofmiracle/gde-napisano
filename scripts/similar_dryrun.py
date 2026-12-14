"""Сухой прогон блока A на копии базы: какие открытые заявки закрылись бы ответом на заявку N.
Рабочая база не меняется: копируется во временную папку, модели — настоящие из .env.

    /opt/gde-venv/bin/python scripts/similar_dryrun.py [--answered]   # по всем отвеченным заявкам
"""
from __future__ import annotations

import json
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.config import Settings  # noqa: E402
from app.services import build_services  # noqa: E402


def main() -> int:
    base = Settings()
    tmp = Path(tempfile.mkdtemp(prefix="gn-sim-"))
    rt = tmp / "runtime"
    rt.mkdir()
    src = sqlite3.connect(str(base.data_dir / "docagent.sqlite3"))
    dst = sqlite3.connect(str(rt / "docagent.sqlite3"))
    src.backup(dst)
    src.close(); dst.close()
    shutil.copytree(base.data_dir / "qdrant", rt / "qdrant") if (base.data_dir / "qdrant").exists() else None
    s = Settings(data_dir=rt, qdrant_path=str(rt / "qdrant"), qdrant_url="", index_on_start=False,
                 smtp_host="", imap_host="")
    svc = build_services(s)
    try:
        if "--e2e" in sys.argv:
            return e2e(svc)
        out = []
        for r in svc.db.query("SELECT id, question, faq_id FROM escalations WHERE status='answered' AND faq_id IS NOT NULL"):
            found = svc.escalations.find_similar(r["id"], r["faq_id"])
            out.append({"answered": r["id"], "question": r["question"], "faq_id": r["faq_id"],
                        "close": [(f["id"], f["similarity"], f["rerank"], f["question"][:90]) for f in found
                                  if f["level"] == "close"],
                        "suggest": [(f["id"], f["similarity"], f["rerank"], f["entities_agree"], f["question"][:90])
                                    for f in found if f["level"] == "suggest"]})
        print(json.dumps(out, ensure_ascii=False, indent=1))
    finally:
        svc.close()
        shutil.rmtree(tmp, ignore_errors=True)
    return 0


def e2e(svc) -> int:
    """Временные заявки на копии базы: та же формулировка закрывается, соседняя тема — нет,
    реальные заявки не меняются."""
    before = {r["id"]: (r["status"], r["expert_answer"]) for r in svc.db.query("SELECT * FROM escalations")}
    q = "Сколько дней даётся на согласование сметы руководителем проекта в технической дирекции?"
    a = svc.escalations.create(q, "not_found", session_id="web-e2e-sim-1")["id"]
    b = svc.escalations.create("Сколько дней даётся руководителю проекта в технической дирекции на согласование сметы?",
                               "not_found", session_id="tg-990000001")["id"]
    c = svc.escalations.create("Сколько дней даётся на согласование договора с субподрядчиком в технической дирекции?",
                               "not_found", session_id="web-e2e-sim-3")["id"]
    res = svc.escalations.answer(a, "ОТВЕТ: тестовый ответ, 3 рабочих дня.", expert="e2e")
    after = {r["id"]: (r["status"], r["expert_answer"]) for r in svc.db.query("SELECT * FROM escalations")}
    changed_real = [i for i, v in before.items() if after.get(i) != v]
    tg = [i["id"] for i in svc.escalations.pending_notifications("tg-990000001")]
    m_b = svc.faq.match_question(svc.escalations.get(b)["question"], res["faq_id"])
    m_c = svc.faq.match_question(svc.escalations.get(c)["question"], res["faq_id"])
    print(json.dumps({"answer": res, "b_status": svc.escalations.get(b)["status"], "b_match": m_b,
                      "c_status": svc.escalations.get(c)["status"], "c_match": m_c,
                      "tg_pending": tg, "real_changed": changed_real}, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
