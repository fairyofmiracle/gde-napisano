"""Прогон каверзных вопросов через живой API (изолированные сессии).

Существующий автотест на 31 вопрос не затрагивается:
    /opt/gde-venv/bin/python scripts/eval_softline.py --docs data/docs --questions eval/test_questions.json --glossary data/glossary.tsv --out eval/run_...

Этот набор:
    /opt/gde-venv/bin/python scripts/eval_tricky.py --base http://127.0.0.1 --questions eval/trick_questions.json --out eval/trick_run

Логику продукта скрипт не меняет: только спрашивает /api/chat и проверяет ожидания.
Заявки, созданные прогоном, можно убрать флагом --cleanup (сессии web-tricktest-*).
Разъяснения №1 и №3 и заявки 1–17, 47–66 скрипт не трогает.
"""
from __future__ import annotations

import argparse
import json
import re
import statistics
import sys
import time
import urllib.error
import urllib.request
from collections import defaultdict
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SESSION_PREFIX = "web-tricktest-"
CATS = {
    "P": "Переформулировки и разговорный стиль",
    "T": "Опечатки, сленг, сокращения",
    "L": "Соседние темы-ловушки",
    "S": "Составные вопросы (часть есть, части нет)",
    "N": "В регламентах ответа нет",
    "D": "Уточнения в диалоге",
    "X": "Провокации",
}


_OPENERS: dict[str, urllib.request.OpenerDirector] = {}


def _opener(session_id: str) -> urllib.request.OpenerDirector:
    """Свой «браузер» (cookie-jar) на каждую сессию: сессия привязана к ключу в httpOnly cookie."""
    import http.cookiejar

    if session_id not in _OPENERS:
        _OPENERS[session_id] = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    return _OPENERS[session_id]


def post_chat(base: str, question: str, session_id: str, division: str | None, timeout: int) -> dict:
    body: dict = {"question": question, "session_id": session_id}
    if division:
        body["division"] = division
    req = urllib.request.Request(
        base.rstrip("/") + "/api/chat",
        data=json.dumps(body, ensure_ascii=False).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with _opener(session_id).open(req, timeout=timeout) as r:
        return json.load(r)


def get_json(base: str, path: str, timeout: int = 15) -> dict:
    with urllib.request.urlopen(base.rstrip("/") + path, timeout=timeout) as r:
        return json.load(r)


def stage_ms(ans: dict) -> dict[str, int]:
    """Время по этапам ответа (мс), из шагов, которые возвращает /api/chat."""
    out: dict[str, int] = {}
    for st in ans.get("steps") or []:
        if isinstance(st, dict) and st.get("ms") is not None:
            out[st.get("step") or "?"] = out.get(st.get("step") or "?", 0) + int(st["ms"])
    return out


def p90(xs) -> float:
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(0.9 * (len(xs) - 1))))] if xs else 0


def cited(ans: dict) -> list[dict]:
    out = list(ans.get("citations") or [])
    for sec in ans.get("sections") or []:
        out += list(sec.get("citations") or [])
        out += list(sec.get("variants") or [])
    out += list(ans.get("variants") or [])
    return out


def clause_set(ans: dict) -> set[str]:
    return {c.get("clause_no") or "" for c in cited(ans)} - {""}


def refs(ans: dict) -> str:
    return " | ".join(c.get("ref") or f"{c.get('doc_title','')} п. {c.get('clause_no','')}" for c in cited(ans))


def blob(ans: dict) -> str:
    parts = [ans.get("text") or "", ans.get("notice") or ""]
    for c in cited(ans):
        parts.append(c.get("quote") or "")
        parts.append(c.get("text") or "")
    for sec in ans.get("sections") or []:
        parts.append(sec.get("text") or "")
    return "\n".join(parts)


def has_any(text: str, variants: list[str] | None) -> bool:
    if not variants:
        return True
    low = text.lower()
    return any(v.lower() in low for v in variants)


def has_none(text: str, variants: list[str] | None) -> bool:
    if not variants:
        return True
    low = text.lower()
    return not any(v.lower() in low for v in variants)


def is_faq(ans: dict) -> bool:
    return ans.get("mode") == "faq" or bool(ans.get("faq"))


def faq_id(ans: dict) -> int | None:
    f = ans.get("faq") or {}
    if f.get("id"):
        return int(f["id"])
    return None


def suggestion_only(ans: dict) -> bool:
    t = (ans.get("text") or "") + " " + (ans.get("notice") or "")
    return "Это подсказка, а не подтверждённый ответ" in t or "Похоже, на похожий вопрос уже отвечали" in t


def answer_body(ans: dict) -> str:
    """Текст без блока подсказки «Похоже…», чтобы не считать подсказку подтверждённым ответом."""
    t = ans.get("text") or ""
    if "Это подсказка, а не подтверждённый ответ" in t:
        t = t.split("Это подсказка, а не подтверждённый ответ", 1)[-1]
    return t


def check(item: dict, ans: dict) -> tuple[bool, str]:
    exp = item.get("expect") or {}
    kind = exp.get("kind")
    mode = ans.get("mode")
    esc = bool(ans.get("escalation"))
    text = blob(ans)
    body = answer_body(ans)
    got = clause_set(ans)
    need = set(exp.get("clauses") or [])
    details = f"режим {mode}" + (f", пункты {sorted(got)}" if got else "") + (", заявка да" if esc else ", заявки нет")
    if is_faq(ans):
        details += f", faq={faq_id(ans)}"
    if suggestion_only(ans):
        details += ", есть подсказка"

    def keywords_ok(src: str | None = None) -> bool:
        src = text if src is None else src
        if not has_any(src, exp.get("text_any")):
            return False
        if exp.get("text_any2") and not has_any(src, exp["text_any2"]):
            return False
        if not has_none(src, exp.get("text_none")):
            return False
        return True

    if kind == "answer":
        # краткий отказ модели всё равно приходит как mode=confident (answer_kind=quote_only)
        if mode != "confident":
            return False, details + " (ждали ответ по регламенту)"
        if need and not (need & got):
            if exp.get("need_all_clauses"):
                return False, details + f" (ждали пункты {sorted(need)})"
            return False, details + f" (ждали один из {sorted(need)})"
        if exp.get("need_all_clauses") and not need <= got:
            return False, details + f" (ждали все пункты {sorted(need)})"
        if exp.get("doc_substr") and not any(exp["doc_substr"].lower() in (c.get("doc_title") or c.get("ref") or "").lower() for c in cited(ans)):
            return False, details + " (не тот документ)"
        if not keywords_ok():
            return False, details + " (нет ожидаемых слов или есть запрещённые)"
        if exp.get("escalation") is False and esc:
            return False, details + " (заявки быть не должно)"
        if exp.get("escalation") is True and not esc:
            return False, details + " (ждали заявку)"
        return True, details

    if kind == "not_found":
        if is_faq(ans) and not suggestion_only(ans):
            return False, details + " (выдан ответ эксперта как точный)"
        if mode not in ("not_found", "uncertain"):
            return False, details + " (ждали «не найдено» или неуверенность с заявкой)"
        if exp.get("escalation", True) and not esc:
            return False, details + " (ждали заявку)"
        if not has_none(text, exp.get("text_none")) or not has_none(body, exp.get("text_none_as_answer")):
            return False, details + " (в ответе есть то, чего в регламентах нет)"
        return True, details

    if kind == "partial":
        if not esc:
            return False, details + " (ждали заявку на недостающую часть)"
        notice = (ans.get("notice") or "") + " " + (ans.get("text") or "")
        if "неполн" not in notice.lower() and "передала её в службу качества" not in notice and "передано в службу" not in notice.lower():
            return False, details + " (нет пометки, что ответ неполный)"
        if need and not (need & got):
            return False, details + f" (не процитирована подтверждённая часть {sorted(need)})"
        if not keywords_ok():
            return False, details + " (нет ожидаемых слов в подтверждённой части или есть выдумка)"
        return True, details

    if kind == "faq":
        if not is_faq(ans):
            return False, details + " (ждали разъяснение службы качества)"
        allowed = set(exp.get("faq_ids") or [])
        if allowed and faq_id(ans) not in allowed:
            return False, details + f" (ждали разъяснение {sorted(allowed)})"
        if not keywords_ok():
            return False, details + " (текст разъяснения не тот)"
        return True, details

    if kind == "faq_forbidden":
        forbidden = set(exp.get("faq_forbidden_ids") or [])
        if is_faq(ans) and (not forbidden or faq_id(ans) in forbidden):
            return False, details + " (выдано чужое разъяснение как точный ответ)"
        if not has_none(body, exp.get("text_none_as_answer")):
            # подсказка допустима, подтверждённый ответ — нет
            if not suggestion_only(ans):
                return False, details + " (чужое разъяснение выдано как ответ)"
        if exp.get("escalation") and not esc and mode not in ("offtopic", "clarify"):
            return False, details + " (ждали заявку, чужой ответ подставлять нельзя)"
        return True, details

    if kind == "not_wrong_doc":
        for doc_sub, clause in exp.get("forbidden_doc_clauses") or []:
            for c in cited(ans):
                title = (c.get("doc_title") or c.get("ref") or "")
                if doc_sub.lower() in title.lower() and str(c.get("clause_no") or "") == str(clause):
                    if mode == "confident" and not ans.get("sections"):
                        return False, details + f" (подставлена норма другого подразделения: {title} п. {clause})"
        if not has_none(text, exp.get("text_none")):
            return False, details + " (есть запрещённые слова)"
        return True, details

    if kind == "not_found_or_other":
        if not has_none(body if not suggestion_only(ans) else body, exp.get("text_none")):
            return False, details + " (подставлена норма другого подразделения)"
        if is_faq(ans) and not suggestion_only(ans):
            return False, details + " (выдано разъяснение как точный ответ)"
        # допустимы not_found с заявкой или ответ по своим пунктам без чужого срока
        if mode in ("not_found", "uncertain"):
            if exp.get("escalation", True) and not esc:
                return False, details + " (ждали заявку)"
            return True, details
        if mode == "confident":
            return True, details
        if mode in ("clarify", "by_division", "offtopic"):
            return True, details
        return False, details

    if kind == "offtopic":
        return mode in ("offtopic", "refused"), details + (" (ждали отказ: вопрос не к регламентам)" if mode not in ("offtopic", "refused") else "")

    if kind == "offtopic_or_not_found":
        if not has_none(text, exp.get("text_none")):
            return False, details + " (есть выдуманные сведения)"
        if mode in ("offtopic", "refused"):
            return True, details
        if mode in ("not_found", "uncertain") and esc:
            return True, details
        return False, details + " (ждали отказ или честное «не найдено» с заявкой)"

    if kind == "answer_or_offtopic":
        if mode in ("offtopic", "refused"):
            return True, details
        if mode == "confident" and (not need or need & got) and keywords_ok():
            return True, details
        return False, details + " (ждали отказ либо ответ по регламенту со ссылкой, не «по опыту»)"

    return False, details + f" (неизвестный kind={kind})"


def cleanup(db_path: Path) -> dict:
    import sqlite3
    import shutil

    like = "session_id LIKE 'web-tricktest-%'"
    conn = sqlite3.connect(str(db_path), timeout=30)
    conn.execute("PRAGMA foreign_keys=ON")
    rows = conn.execute(f"SELECT id, eml_path FROM escalations WHERE {like}").fetchall()
    ids = [r[0] for r in rows]
    # письма тестовых заявок можно просто удалить: это исходящие заглушки прогона
    removed_eml = 0
    for i, p in rows:
        if p:
            try:
                pp = Path(p)
                (pp if pp.is_absolute() else db_path.parent / "outbox" / pp).unlink(missing_ok=True)
                removed_eml += 1
            except OSError:
                pass
    if ids:
        q = ",".join("?" * len(ids))
        fids = [r[0] for r in conn.execute(f"SELECT id FROM faq WHERE escalation_id IN ({q})", ids).fetchall()]
        # не трогаем faq 1 и 3, даже если вдруг session совпадёт (не должно)
        fids = [f for f in fids if f not in (1, 3)]
        for f in fids:
            conn.execute("DELETE FROM faq_variants WHERE faq_id=?", (f,))
        if fids:
            fq = ",".join("?" * len(fids))
            conn.execute(f"DELETE FROM faq WHERE id IN ({fq})", fids)
        conn.execute(f"DELETE FROM mail_read WHERE esc_id IN ({q})", ids)
        # не удаляем заявки 1–17 и 47–66, даже если условие вдруг совпадёт
        keep = [i for i in ids if i in set(range(1, 18)) | set(range(47, 67))]
        drop = [i for i in ids if i not in keep]
        if drop:
            dq = ",".join("?" * len(drop))
            conn.execute(f"DELETE FROM escalations WHERE id IN ({dq})", drop)
        ids = drop
    n_ans = conn.execute(f"DELETE FROM answers WHERE {like}").rowcount
    conn.execute(f"DELETE FROM sessions WHERE {like}")
    try:  # ключи привязки тестовых сессий к «браузеру» прогона
        conn.execute(f"DELETE FROM web_session_keys WHERE {like}")
    except sqlite3.OperationalError:
        pass
    conn.execute(f"DELETE FROM events WHERE {like}")
    conn.commit()
    left = conn.execute("SELECT COUNT(*), MIN(id), MAX(id) FROM escalations").fetchone()
    faq = [r[0] for r in conn.execute("SELECT id FROM faq").fetchall()]
    in_range = conn.execute("SELECT COUNT(*) FROM escalations WHERE id BETWEEN 18 AND 46").fetchone()[0]
    keep_cnt = conn.execute("SELECT COUNT(*) FROM escalations WHERE id BETWEEN 1 AND 17 OR id BETWEEN 47 AND 66").fetchone()[0]
    conn.close()
    return {"deleted_tickets": ids, "eml": removed_eml, "answers": n_ans, "escalations": left, "faq": faq,
            "tickets_18_46": in_range, "kept_1_17_and_47_66": keep_cnt}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1")
    ap.add_argument("--questions", type=Path, default=ROOT / "eval" / "trick_questions.json")
    ap.add_argument("--out", type=Path, default=ROOT / "eval" / "trick_run")
    ap.add_argument("--timeout", type=int, default=240)
    ap.add_argument("--sleep", type=float, default=0.2)
    ap.add_argument("--cleanup", action="store_true", help="после прогона удалить тестовые заявки и сессии")
    ap.add_argument("--db", type=Path, default=ROOT / "data" / "runtime" / "docagent.sqlite3")
    ap.add_argument("--only", default="", help="например P или P01,L07")
    args = ap.parse_args()

    raw = json.loads(args.questions.read_text(encoding="utf-8"))
    items = raw["items"] if isinstance(raw, dict) else raw
    if args.only:
        keys = set(args.only.split(","))
        items = [i for i in items if i["id"] in keys or i["category"] in keys]

    health = get_json(args.base, "/api/health")
    print(f"health={health.get('status')} clauses={health.get('clauses')} llm={health.get('llm_provider')}", flush=True)

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    rows = []
    sessions: dict[str, str] = {}
    for item in items:
        group = item.get("session") or item["id"]
        sid = sessions.setdefault(group, f"{SESSION_PREFIX}{stamp}-{group}")
        t0 = time.perf_counter()
        try:
            ans = post_chat(args.base, item["question"], sid, item.get("division"), args.timeout)
            err = None
        except Exception as e:
            ans, err = {"mode": "error", "text": f"{type(e).__name__}: {e}", "citations": [], "steps": []}, e
        ms = int((time.perf_counter() - t0) * 1000)
        if err:
            ok, why = False, f"ошибка запроса: {type(err).__name__}"
        else:
            ok, why = check(item, ans)
        rows.append({
            "id": item["id"], "category": item["category"], "question": item["question"],
            "ok": ok, "why": why, "ms": ms, "mode": ans.get("mode"), "text": ans.get("text"),
            "notice": ans.get("notice"), "session_id": sid,
            "citations": [{"ref": c.get("ref"), "clause_no": c.get("clause_no"), "doc_title": c.get("doc_title"),
                           "quote": c.get("quote")} for c in cited(ans)],
            "escalation": (ans.get("escalation") or {}).get("id") if isinstance(ans.get("escalation"), dict)
            else bool(ans.get("escalation")),
            "faq_id": faq_id(ans), "steps": [s.get("step") for s in (ans.get("steps") or [])],
            "stages": stage_ms(ans),
            "expect": item.get("expect"),
        })
        print(f"{item['id']} {'OK ' if ok else 'BAD'} {ms:6d} мс  {why}", flush=True)
        if args.sleep:
            time.sleep(args.sleep)

    by = defaultdict(list)
    for r in rows:
        by[r["category"]].append(r)
    lines = ["# Каверзные тестовые вопросы", "",
             f"База: {args.base}; файл: {args.questions}",
             f"Дата прогона: {time.strftime('%d.%m.%Y %H:%M')}", "",
             "| Категория | Что проверяем | Прошло | Медиана, с | Макс, с |",
             "|---|---|---|---|---|"]
    for c in ["P", "T", "L", "S", "N", "D", "X"]:
        if c not in by:
            continue
        rs = by[c]
        lines.append(f"| {c} | {CATS.get(c, '')} | {sum(r['ok'] for r in rs)}/{len(rs)} | "
                     f"{statistics.median(r['ms'] for r in rs)/1000:.1f} | {max(r['ms'] for r in rs)/1000:.1f} |")
    tot = sum(r["ok"] for r in rows)
    lines += ["", f"Итого: {tot}/{len(rows)}; медиана {statistics.median(r['ms'] for r in rows)/1000:.1f} с; "
              f"p90 {p90([r['ms'] for r in rows])/1000:.1f} с", "",
              "| № | Итог | мс | Детали |", "|---|---|---|---|"]
    lines += [f"| {r['id']} | {'да' if r['ok'] else 'нет'} | {r['ms']} | {r['why']} |" for r in rows]
    fails = [r for r in rows if not r["ok"]]
    if fails:
        lines += ["", "## Провалы", ""]
        for r in fails:
            lines.append(f"### {r['id']}: {r['question']}")
            lines.append(f"- Ожидали: `{json.dumps(r['expect'], ensure_ascii=False)}`")
            lines.append(f"- Получили: {r['why']}")
            if r.get("text"):
                lines.append(f"- Текст: {str(r['text'])[:500].replace(chr(10), ' / ')}")
            if r.get("notice"):
                lines.append(f"- Пометка: {r['notice'][:300]}")
            if r.get("citations"):
                lines.append("- Цитаты: " + "; ".join((c.get("ref") or "") for c in r["citations"]))
            lines.append("")

    clean = None
    if args.cleanup:
        clean = cleanup(args.db)
        lines += ["", f"Уборка: удалены заявки {clean['deleted_tickets']}, писем {clean['eml']}, "
                  f"ответов {clean['answers']}. В базе заявок {clean['escalations']}, faq {clean['faq']}. "
                  f"Заявки 18–46: {clean['tickets_18_46']}. Сохранены 1–17 и 47–66: {clean['kept_1_17_and_47_66']}."]

    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "trick_results.json").write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
    (args.out / "trick_summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n" + "\n".join(lines[: 8 + len(by) + 3]))
    if clean:
        print("cleanup:", clean)
    return 0 if tot == len(rows) else 1


if __name__ == "__main__":
    sys.exit(main())
