"""База разъяснений службы качества (FAQ): ответы экспертов на вопросы, которых нет в регламентах.

Разъяснение привязано к исходному вопросу и, если был найден, к пункту регламента. Хранится отдельно
от регламентов (их бот не меняет) и ищется по смыслу вопроса до поиска по регламентам.

К каждому разъяснению сохраняются перефразировки вопроса (их пишет модель при сохранении ответа), у каждой
свой вектор. Сходство считается по лучшему из вариантов, потом решает реранкер на паре «новый вопрос — вариант».
Два уровня: уверенное совпадение (ответ выдаётся как разъяснение) и «похоже» (только подсказка, обычный поиск
по регламентам продолжается).
"""
from __future__ import annotations

import json
import logging
import re
import threading

import numpy as np

from app.escalation import capitalize_first
from app.llm.prompts import PARAPHRASE_SYSTEM
from app.memory import from_blob, to_blob
from app.text import normalize, tokens

log = logging.getLogger(__name__)


def overlap(a: str, b: str) -> float:
    ta, tb = set(tokens(a)), set(tokens(b))
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / min(len(ta), len(tb))


_ENT_WORD = re.compile(r"[A-Za-zА-Яа-яЁё0-9][A-Za-zА-Яа-яЁё0-9\-]*")


def entity_words(text: str) -> list[str]:
    """Слова-«сущности» вопроса: названия с заглавной буквы (не первое слово), аббревиатуры (ТД, DPC, УПД),
    латиница и числа. Города, подразделения, системы и сроки: то, чем два похожих вопроса различаются."""
    out = []
    for i, m in enumerate(_ENT_WORD.finditer(text or "")):
        w = m.group(0).strip("-")
        if not w:
            continue
        if w.isdigit() or re.search(r"[A-Za-z]", w) or (len(w) >= 2 and w.isupper()) \
                or (i > 0 and len(w) >= 4 and w[0].isupper()):
            out.append(w)
    return out


def _stems5(text: str, synonyms) -> set[str]:
    """Первые 5 букв каждого слова; для совпадений из словаря синонимов — ещё основы всех форм группы
    (ТД и «Техническая дирекция» дают один и тот же набор, порядок записи в словаре не важен)."""
    keys: set[str] = set()
    for w in _ENT_WORD.findall(normalize(text or "")):
        keys.add(w[:5])
        if synonyms is not None and not w.isdigit():
            try:
                expanded = synonyms.expand(w) if hasattr(synonyms, "expand") else synonyms.canonical(w)
            except Exception:  # noqa: BLE001
                expanded = ""
            for x in _ENT_WORD.findall(normalize(expanded or "")):
                keys.add(x[:5])
    if synonyms is not None and text:
        try:
            for g, *_ in synonyms.find(text):
                for term in g.terms:
                    for part, _ in term.parts:
                        keys.add(part[:5] if len(part) >= 5 else part)
                    for x in _ENT_WORD.findall(term.text):
                        keys.add(x[:5])
        except Exception:  # noqa: BLE001
            pass
    return keys


# Слова, которые сами по себе не задают предмет вопроса (срок, порядок, действия вроде «подписать»).
# Предмет — то, о чём спрашивают: заявка, договор, смета, парковка, спецификация и т. п.
_GENERIC_TOPIC = {
    "срок", "размер", "порядк", "вопрос", "ответ", "ответственн", "правил", "пункт", "услови",
    "дат", "день", "дней", "посл", "перед", "через", "среди", "внутр",
    "сотрудник", "работник", "человек", "специалист", "часть", "структур", "компани", "служб", "отдел",
    "организац", "документ", "информац", "требован", "ограничен", "расчет", "расчёт", "наличи",
    "возможн", "возможност", "решен", "проверк", "подтвержден", "утвержден", "запрос", "разрешен",
    "полномоч", "вердикт", "подготовк", "согласован", "подписан", "реализац", "реали", "валидац",
    "валид", "выполнен", "действи", "направлен", "запуст",
    # связки и вопросные слова, не предмет: «в том числе», «сколько стоит»
    "числ", "включ", "также", "именно", "например", "касательн", "относительн",
    "скольк", "каков", "почему", "зачем", "повтор",
}

_VERB_LONG = re.compile(r"(?:ирова|оват|овыват|ыват|ать|ять|ует|ает|яет|ивает|ывает|ирует)$")
_VERB_SHORT = re.compile(r"(?:ит|ет|ут|ют|лся|ешь|ишь|йте)$")
# Короткие частые глаголы, которые не проходят порог длины для -ит/-ет («билет» при этом остаётся предметом).
_SHORT_VERBS = {
    "стоит", "стоят", "стоял", "дают", "дали", "будет", "могут", "может", "надо", "нужно",
}


def _looks_like_verb(stem: str) -> bool:
    """Глагольные окончания. Короткие (-ет, -ит) только у длинных слов, чтобы не задеть «смету», «билет»."""
    if stem in _SHORT_VERBS:
        return True
    if _VERB_LONG.search(stem):
        return True
    return len(stem) >= 6 and bool(_VERB_SHORT.search(stem))


def _canon_text(text: str, synonyms) -> str:
    if not text:
        return ""
    if synonyms is None:
        return text
    try:
        if hasattr(synonyms, "expand"):
            return synonyms.expand(text) or text
        return synonyms.canonical(text) or text
    except Exception:  # noqa: BLE001
        return text


def topic_stems(text: str, synonyms=None) -> set[str]:
    """Основы ключевых существительных-предметов вопроса. Сокращения и синонимы из словаря
    приводятся к главной формулировке группы («субподрядчик» и «субподрядная организация» — одно)."""
    # Только форма со словарём синонимов: иначе «техдирекция» и «техническая дирекция» расходятся
    # по первым буквам и ложно не совпадают.
    raw = set(tokens(_canon_text(text, synonyms) or text or ""))
    out: set[str] = set()
    for t in raw:
        if len(t) < 4 or t.isdigit() or t in _GENERIC_TOPIC or _looks_like_verb(t):
            continue
        out.add(t)
        if len(t) >= 5:
            out.add(t[:5])
    return out


def _topic_match(need: set[str], have: set[str]) -> bool:
    for t in need:
        if t in have:
            continue
        key = t[:5] if len(t) >= 5 else t
        if not any((h[:5] if len(h) >= 5 else h) == key for h in have):
            return False
    return True


def topics_agree(question: str, stored, synonyms=None) -> bool:
    """Предмет нового вопроса есть в сохранённом вопросе или его перефразировках.
    «Договор с субподрядчиком» и «валидация заявки» — разные предметы, даже если оба про техдирекцию."""
    texts = [stored] if isinstance(stored, str) else list(stored)
    have: set[str] = set()
    for t in texts:
        have |= topic_stems(t, synonyms)
    need = topic_stems(question, synonyms)
    if not need:
        return True
    return _topic_match(need, have)


def entities_agree(question: str, stored, synonyms=None) -> bool:
    """Сущности и предмет нового вопроса и сохранённого совпадают: всё названное в сохранённом
    (город, подразделение, аббревиатура, число) названо и в новом, и наоборот; ключевые существительные
    предмета нового вопроса есть в сохранённом (с учётом словаря синонимов). «Парковка в Казани» и
    «парковка в Москве», DPC и SOC, заявка и договор не совпадают. ТД и «Техническая дирекция» — одно."""
    texts = [stored] if isinstance(stored, str) else list(stored)
    new_keys = _stems5(question, synonyms)
    old_keys: set[str] = set()
    for t in texts:
        old_keys |= _stems5(t, synonyms)
    # сущности, названные в исходном вопросе эксперта (с заглавной буквы в правильно записанном вопросе)
    for w in entity_words(texts[0] if texts else ""):
        if not _entity_covered(w, new_keys, synonyms):
            return False
    for w in entity_words(question):
        if not _entity_covered(w, old_keys, synonyms):
            return False
    return topics_agree(question, texts, synonyms)


def _entity_covered(word: str, hay_keys: set[str], synonyms) -> bool:
    """Сущность есть в другом тексте: либо само слово, либо его раскрытие из словаря
    («ТД» покрывается «технической дирекцией», даже если букв «тд» там нет)."""
    ks = _stems5(word, synonyms)
    if not ks:
        return True
    if ks <= hay_keys:
        return True
    canon = _canon_text(word, synonyms)
    if canon and normalize(canon) != normalize(word):
        ck = _stems5(canon, synonyms)
        if ck and ck <= hay_keys:
            return True
    return False


def clean_paraphrases(question: str, raw, limit: int) -> list[str]:
    """Только короткие самостоятельные вопросы без повторов и без самого исходного вопроса."""
    if isinstance(raw, str):
        raw = [raw]
    out, seen = [], {normalize(question)}
    for x in raw if isinstance(raw, list) else []:
        t = " ".join(str(x).split()).strip(" \"'«»")
        if not (8 <= len(t) <= 200) or t[:1] in "{[" or '":' in t or normalize(t) in seen:
            continue
        seen.add(normalize(t))
        out.append(t)
    return out[:max(0, limit)]


class FAQ:
    def __init__(self, db, settings, embedder, reranker=None, llm=None, synonyms=None) -> None:
        self.db = db
        self.settings = settings
        self.embedder = embedder
        self.reranker = reranker
        self.llm = llm
        self.synonyms = synonyms
        self._lock = threading.Lock()
        self._cache = None

    # --- перефразировки ----------------------------------------------------------------
    def generate_variants(self, question: str) -> tuple[list[str], list[dict]]:
        """Перефразировки от модели, прошедшие фильтр, и отброшенные (с оценками и причиной).
        Фильтр: вектор не ниже FAQ_VARIANT_MIN_SIM к исходному вопросу и реранкер на паре
        «исходный вопрос — вариант» не ниже FAQ_VARIANT_MIN_RERANK: так отсеиваются варианты, ушедшие в сторону."""
        n = int(getattr(self.settings, "faq_paraphrases", 0) or 0)
        if n <= 0 or self.llm is None:
            return [], []
        try:
            r = self.llm.chat(PARAPHRASE_SYSTEM.format(n=n), f"Вопрос: {question}", json_mode=True)
            text = (r.text or "").strip()
            a, b = text.find("{"), text.rfind("}")
            data = json.loads(text[a:b + 1]) if a >= 0 <= b else {}
            cands = clean_paraphrases(question, data.get("paraphrases"), min(10, max(n, 5)))
        except Exception as e:  # без перефразировок разъяснение работает по исходному вопросу
            log.warning("перефразировки не созданы: %s", type(e).__name__)
            return [], []
        if not cands:
            return [], []
        s = self.settings
        try:
            vecs = self.embedder.embed_queries([question] + cands)
            sims = [float(x) for x in vecs[1:] @ vecs[0]]
            rrs = ([float(x) for x in self.reranker.score(question, cands)] if self.reranker is not None
                   else [1.0] * len(cands))
        except Exception as e:  # не смогли оценить: лучше без вариантов, чем с непроверенными
            log.warning("перефразировки не проверены, не сохраняю: %s", type(e).__name__)
            return [], []
        kept, dropped = [], []
        for t, sim, rr in zip(cands, sims, rrs):
            why = []
            if sim < s.faq_variant_min_sim:
                why.append(f"вектор {sim:.2f} < {s.faq_variant_min_sim}")
            if rr < s.faq_variant_min_rerank:
                why.append(f"реранкер {rr:.2f} < {s.faq_variant_min_rerank}")
            if why:
                dropped.append({"text": t, "sim": round(sim, 3), "rerank": round(rr, 3), "why": "; ".join(why)})
            else:
                kept.append(t)
        return kept, dropped

    def make_paraphrases(self, question: str) -> list[str]:
        kept, dropped = self.generate_variants(question)
        for d in dropped:
            log.info("перефразировка отброшена (%s): %s", d["why"], d["text"])
        return kept

    def _with_canonical(self, question: str, variants: list[str]) -> list[str]:
        """К перефразировкам добавляем форму вопроса со словарём синонимов (главные слова групп)."""
        if self.synonyms is None:
            return variants
        canon = self.synonyms.canonical(question)
        have = {normalize(v) for v in variants} | {normalize(question)}
        return variants + ([canon] if canon and normalize(canon) not in have else [])

    def add_variants(self, faq_id: int, variants: list[str]) -> int:
        if not variants:
            return 0
        vecs = self.embedder.embed_queries(variants)
        self.db.executemany("INSERT INTO faq_variants(faq_id, text, q_vec) VALUES(?,?,?)",
                            [(faq_id, t, to_blob(v)) for t, v in zip(variants, vecs)])
        with self._lock:
            self._cache = None
        return len(variants)

    def backfill_variants(self, force: bool = False) -> dict:
        """Перефразировки для разъяснений, у которых их ещё нет (force — пересоздать у всех).
        Возвращает, сколько вариантов создано и какие отброшены фильтром."""
        created, dropped_all = {}, {}
        for r in self.db.query("SELECT id, question FROM faq WHERE active=1"):
            have = self.db.query("SELECT COUNT(*) AS n FROM faq_variants WHERE faq_id=?", (r["id"],))[0]["n"]
            if have and not force:
                continue
            kept, dropped = self.generate_variants(r["question"])
            variants = self._with_canonical(r["question"], kept)
            if variants:
                if force:
                    self.db.execute("DELETE FROM faq_variants WHERE faq_id=?", (r["id"],))
                created[r["id"]] = self.add_variants(r["id"], variants)
            if dropped:
                dropped_all[r["id"]] = dropped
        with self._lock:
            self._cache = None
        return {"created": created, "dropped": dropped_all}

    # --- запись и пересчёт -------------------------------------------------------------
    def add(self, question: str, answer: str, *, doc_id: str = "", doc_title: str = "", clause_no: str = "",
            division: str = "", expert: str = "", escalation_id: int | None = None, source: str = "expert") -> int:
        answer = capitalize_first((answer or "").strip())
        vec = self.embedder.embed_queries([question])[0]
        cur = self.db.execute(
            "INSERT INTO faq(question, answer, q_vec, doc_id, doc_title, clause_no, division, source, expert,"
            " escalation_id) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (question, answer, to_blob(vec), doc_id, doc_title, clause_no, division, source, expert, escalation_id))
        faq_id = int(cur.lastrowid)
        with self._lock:
            self._cache = None
        self.add_variants(faq_id, self._with_canonical(question, self.make_paraphrases(question)))
        return faq_id

    def update_question(self, faq_id: int, question: str) -> dict:
        """Меняет формулировку сохранённого вопроса, пересчитывает вектор, заново делает перефразировки.
        Текст ответа эксперта не трогает."""
        row = self.db.query("SELECT id, question, answer FROM faq WHERE id=?", (faq_id,))
        if not row:
            raise ValueError(f"разъяснение №{faq_id} не найдено")
        question = " ".join((question or "").split()).strip()
        if not question:
            raise ValueError("пустой вопрос")
        old = row[0]["question"]
        vec = self.embedder.embed_queries([question])[0]
        self.db.execute("UPDATE faq SET question=?, q_vec=? WHERE id=?", (question, to_blob(vec), faq_id))
        self.db.execute("DELETE FROM faq_variants WHERE faq_id=?", (faq_id,))
        kept, dropped = self.generate_variants(question)
        variants = self._with_canonical(question, kept)
        created = self.add_variants(faq_id, variants) if variants else 0
        with self._lock:
            self._cache = None
        return {"id": faq_id, "old_question": old, "question": question, "answer": row[0]["answer"],
                "variants": created, "dropped": dropped}

    def reindex(self) -> dict:
        """Пересчитать векторы вопросов и перефразировок текущей моделью эмбеддингов."""
        rows = self.db.query("SELECT id, question FROM faq")
        var = self.db.query("SELECT id, text FROM faq_variants")
        if rows:
            vecs = self.embedder.embed_queries([r["question"] for r in rows])
            for r, v in zip(rows, vecs):
                self.db.execute("UPDATE faq SET q_vec=? WHERE id=?", (to_blob(v), r["id"]))
        if var:
            vecs = self.embedder.embed_queries([r["text"] for r in var])
            for r, v in zip(var, vecs):
                self.db.execute("UPDATE faq_variants SET q_vec=? WHERE id=?", (to_blob(v), r["id"]))
        with self._lock:
            self._cache = None
        return {"total": len(rows), "variants": len(var), "updated": len(rows) + len(var)}

    # --- поиск -------------------------------------------------------------------------
    def _load(self):
        """(матрица векторов, список (faq-строка, текст варианта)): исходный вопрос и все перефразировки."""
        with self._lock:
            if self._cache is None:
                faqs = {r["id"]: r for r in self.db.query("SELECT * FROM faq WHERE active=1")}
                vecs, meta = [], []
                for r in faqs.values():
                    v = from_blob(r["q_vec"])
                    if v is not None and v.size:
                        vecs.append(v)
                        meta.append((r, r["question"]))
                for r in self.db.query("SELECT faq_id, text, q_vec FROM faq_variants"):
                    v = from_blob(r["q_vec"])
                    if r["faq_id"] in faqs and v is not None and v.size:
                        vecs.append(v)
                        meta.append((faqs[r["faq_id"]], r["text"]))
                dim = vecs[0].size if vecs else 1
                keep = [i for i, v in enumerate(vecs) if v.size == dim]
                mat = np.stack([vecs[i] for i in keep]) if keep else np.zeros((0, 1), dtype=np.float32)
                self._cache = (mat, [meta[i] for i in keep])
            return self._cache

    def _result(self, r, sim: float, hits: int, *, suggest: bool, variant: str, rerank: float | None) -> dict:
        s = self.settings
        return {"id": r["id"], "question": r["question"], "answer": capitalize_first(r["answer"]),
                "created_at": r["created_at"], "doc_id": r["doc_id"], "doc_title": r["doc_title"],
                "clause_no": r["clause_no"], "division": r["division"], "expert": r["expert"],
                "escalation_id": r["escalation_id"], "similarity": round(sim, 3), "hits": hits,
                "review_suggested": hits >= max(1, s.review_repeat_threshold),
                "suggest": suggest, "variant": variant, "rerank": None if rerank is None else round(rerank, 3)}

    def lookup(self, question: str, q_vec=None, division: str = "") -> dict | None:
        """Лучшее разъяснение. suggest=False: уверенное совпадение, ответ выдаётся как разъяснение.
        suggest=True: «похоже», только подсказка (счётчик обращений не растёт)."""
        mat, meta = self._load()
        if not meta:
            return None
        if q_vec is None:
            q_vec = self.embedder.embed_queries([question])[0]
        if mat.shape[1] != q_vec.size:
            return None
        sims = mat @ q_vec
        s = self.settings
        # со словарём синонимов: тот же вопрос, где «фитнес», «тренажёрный зал» и т. п. заменены главным словом группы
        canon_q = self.synonyms.canonical(question) if self.synonyms is not None else ""
        if canon_q and normalize(canon_q) != normalize(question):
            sims = np.maximum(sims, mat @ self.embedder.embed_queries([canon_q])[0])
        else:
            canon_q = ""
        by_faq: dict[int, list[tuple[float, str]]] = {}
        order: list[int] = []
        for i in np.argsort(-sims):
            r, text = meta[int(i)]
            if division and r["division"] and r["division"] != division:
                continue
            if r["id"] not in by_faq:
                if len(order) >= 5:
                    continue
                by_faq[r["id"]] = []
                order.append(r["id"])
            if len(by_faq[r["id"]]) < 3:
                by_faq[r["id"]].append((float(sims[int(i)]), text))
        rows = {m[0]["id"]: m[0] for m in meta}
        suggestion = None
        for fid in order:
            r, cand = rows[fid], by_faq[fid]
            sim, text = cand[0]
            ov = max(overlap(question, t) for _, t in cand)
            if canon_q and self.synonyms is not None:
                ov = max(ov, max(overlap(canon_q, self.synonyms.canonical(t)) for _, t in cand))
            conf = lambda rr: self._confident(r, sim, text, rr)  # noqa: E731
            same = {normalize(t) for _, t in cand} | {normalize(r["question"])}
            if normalize(question) in same:  # тот же вопрос слово в слово
                return conf(None)
            soft = sim >= s.faq_similarity_soft and ov >= s.faq_min_overlap
            # Ответ эксперта выдаётся как есть только при совпадении сущностей: город, подразделение,
            # аббревиатура, число. Иначе это максимум подсказка «Похоже…».
            stored = [r["question"]] + [t for _, t in cand]
            agree = entities_agree(question, stored, self.synonyms)
            if self.reranker is None:
                if (sim >= s.faq_similarity or soft) and agree:
                    return conf(None)
                if sim >= s.faq_suggest_similarity and ov >= s.faq_min_overlap and suggestion is None:
                    suggestion = self._result(r, sim, 0, suggest=True, variant=text, rerank=None)
                    suggestion["entity_mismatch"] = not agree
                continue
            # Реранкер на паре «новый вопрос — вариант разъяснения»: векторы не отличают «абонемент в спортзал»
            # от «такси», пара вопросов — отличает. Без подтверждения реранкера точного ответа нет даже при
            # почти полном совпадении векторов.
            near = [t for sc, t in cand if sc >= s.faq_suggest_similarity]
            if not near:
                continue
            try:
                scores = [float(x) for x in self.reranker.score(question, near)]
            except Exception:  # сбой реранкера: подтверждения нет, максимум подсказка
                scores = [s.faq_suggest_rerank if soft else 0.0 for _ in near]
            rr = max(scores)
            text = near[scores.index(rr)]
            if rr >= s.faq_rerank_accept and agree:
                return conf(rr)
            if rr >= s.faq_suggest_rerank and suggestion is None:
                suggestion = self._result(r, sim, 0, suggest=True, variant=text, rerank=rr)
                suggestion["entity_mismatch"] = not agree
        return suggestion

    def match_question(self, question: str, faq_id: int) -> dict:
        """Насколько вопрос совпадает с одним разъяснением — тем же механизмом, что и lookup
        (векторы e5 по вопросу и перефразировкам, реранкер на паре, сверка сущностей и предмета).
        level: "close" — надёжно тот же вопрос, "suggest" — похоже, решает эксперт, "" — нет.
        Счётчик обращений к разъяснению не меняется."""
        s = self.settings
        rows = self.db.query("SELECT * FROM faq WHERE id=?", (faq_id,))
        out = {"level": "", "similarity": 0.0, "rerank": None, "entities_agree": False, "variant": ""}
        if not rows or not (question or "").strip():
            return out
        r = rows[0]
        texts, vecs = [r["question"]], [from_blob(r["q_vec"])]
        for v in self.db.query("SELECT text, q_vec FROM faq_variants WHERE faq_id=?", (faq_id,)):
            texts.append(v["text"]); vecs.append(from_blob(v["q_vec"]))
        q_vec = self.embedder.embed_queries([question])[0]
        pairs = [(t, v) for t, v in zip(texts, vecs) if v is not None and v.size == q_vec.size]
        if not pairs:
            return out
        mat = np.stack([v for _, v in pairs])
        sims = mat @ q_vec
        canon_q = self.synonyms.canonical(question) if self.synonyms is not None else ""
        if canon_q and normalize(canon_q) != normalize(question):
            sims = np.maximum(sims, mat @ self.embedder.embed_queries([canon_q])[0])
        else:
            canon_q = ""
        order = [int(i) for i in np.argsort(-sims)][:3]
        cand = [(float(sims[i]), pairs[i][0]) for i in order]
        sim, text = cand[0]
        out.update(similarity=round(sim, 3), variant=text)
        agree = entities_agree(question, texts, self.synonyms)
        out["entities_agree"] = agree
        if normalize(question) in {normalize(t) for t in texts}:
            out["level"] = "close"
            return out
        ov = max(overlap(question, t) for _, t in cand)
        if canon_q and self.synonyms is not None:
            ov = max(ov, max(overlap(canon_q, self.synonyms.canonical(t)) for _, t in cand))
        if self.reranker is None:
            soft = sim >= s.faq_similarity_soft and ov >= s.faq_min_overlap
            if (sim >= s.faq_similarity or soft) and agree:
                out["level"] = "close"
            elif sim >= s.faq_suggest_similarity and ov >= s.faq_min_overlap:
                out["level"] = "suggest"
            return out
        near = [t for sc, t in cand if sc >= s.faq_suggest_similarity]
        if not near:
            return out
        try:
            scores = [float(x) for x in self.reranker.score(question, near)]
        except Exception:  # noqa: BLE001 — без реранкера надёжного совпадения нет
            out["level"] = "suggest" if ov >= s.faq_min_overlap else ""
            return out
        rr = max(scores)
        out.update(rerank=round(rr, 3), variant=near[scores.index(rr)])
        if rr >= s.faq_rerank_accept and agree:
            out["level"] = "close"
        elif rr >= s.faq_suggest_rerank:
            out["level"] = "suggest"
        return out

    def _confident(self, r, sim: float, text: str, rr: float | None) -> dict:
        self.db.execute("UPDATE faq SET hits=hits+1, last_hit_at=datetime('now') WHERE id=?", (r["id"],))
        hits = int(self.db.query("SELECT hits FROM faq WHERE id=?", (r["id"],))[0]["hits"])
        return self._result(r, sim, hits, suggest=False, variant=text, rerank=rr)

    def list(self, limit: int = 200) -> list[dict]:
        out = []
        for r in self.db.query("SELECT * FROM faq ORDER BY id DESC LIMIT ?", (limit,)):
            item = {k: r[k] for k in ("id", "created_at", "question", "answer", "doc_title", "clause_no", "division",
                                      "expert", "escalation_id", "hits", "last_hit_at", "active")}
            item["answer"] = capitalize_first(item["answer"])
            out.append(item)
        return out

    def public_list(self, limit: int = 200) -> list[dict]:
        """Активные разъяснения для витрины хранилища: вопрос, ответ, номер заявки, дата."""
        return [{"id": r["id"], "created_at": r["created_at"], "question": r["question"],
                 "answer": capitalize_first(r["answer"]), "escalation_id": r["escalation_id"]}
                for r in self.db.query(
                    "SELECT id, created_at, question, answer, escalation_id FROM faq "
                    "WHERE active=1 ORDER BY id DESC LIMIT ?", (limit,))]
