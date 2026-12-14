"""Переформулировка вопроса для повторного поиска: правила (без модели) и разбор ответа модели."""
from __future__ import annotations

import re

from app.text import normalize, tokens

# Вежливые и разговорные слова, которые только мешают поиску по словам
_FILLERS = re.compile(
    r"\b(?:подскажите|подскажи|скажите|скажи|пожалуйста|плиз|пжл|будьте добры|"
    r"а|ну|вот|короче|типа|как бы|вообще|у нас|в нашей компании|в компании|мне|меня|я|хочу узнать|"
    r"интересует|вопрос такой|здравствуйте|привет|добрый день|спасибо)\b", re.I)

# Разговорное слово → как это обычно называется в регламентах. Ключ — начало слова.
SYNONYMS: dict[str, str] = {
    "зп": "заработная плата",
    "зарплат": "заработная плата",
    "больничн": "листок нетрудоспособности",
    "отгул": "день отдыха",
    "отпускн": "оплата отпуска",
    "декрет": "отпуск по беременности и родам отпуск по уходу за ребёнком",
    "уволит": "увольнение расторжение трудового договора",
    "увольнят": "увольнение расторжение трудового договора",
    "удалёнк": "дистанционная работа",
    "удаленк": "дистанционная работа",
    "переработ": "сверхурочная работа",
    "командировочн": "суточные командировка",
    "ноут": "ноутбук компьютерное оборудование",
    "комп": "компьютер оборудование",
    "впн": "VPN удалённый доступ",
    "vpn": "удалённый доступ",
    "пропуск": "пропуск доступ в здание",
    "такси": "транспортные расходы",
    "чек": "кассовый чек подтверждающие документы",
    "обед": "перерыв для отдыха и питания",
    "опозда": "нарушение трудовой дисциплины",
    "почт": "электронная почта",
    "пароль": "пароль учётная запись",
    "флешк": "съёмный носитель",
    "справк": "справка выдача документов",
}

_WORD = re.compile(r"[\w-]+", re.U)


def _clean(question: str) -> str:
    q = _FILLERS.sub(" ", question)
    q = re.sub(r"[!?.…,;:]+", " ", q)
    return re.sub(r"\s+", " ", q).strip()


def rule_rewrite(question: str) -> str:
    """Вопрос без вежливых слов плюс официальные термины для разговорных слов.
    Пустая строка — правилам нечего добавить, повторный поиск не нужен."""
    base = _clean(question)
    low = normalize(base)
    extra: list[str] = []
    for word in _WORD.findall(low):
        for key, official in SYNONYMS.items():
            if word.startswith(key) and normalize(official) not in low and official not in extra:
                extra.append(official)
    out = " ".join([base, *extra]).strip()
    if not out or normalize(out) == normalize(question.strip(" ?!.")):
        return ""
    return out


def plain_question(question: str, synonyms=None) -> str:
    """Разговорный вопрос к более прямой формулировке: без «у нас», «подскажите»,
    сокращения из словаря раскрыты (ТД → техническая дирекция). Смысл не дописывается.
    Если менять было нечего, возвращается исходный текст (регистр и знаки вопроса сохранены)."""
    raw = (question or "").strip()
    q = _clean(raw)
    if synonyms is not None:
        try:
            expanded = synonyms.expand(q) if hasattr(synonyms, "expand") else synonyms.canonical(q)
        except Exception:  # noqa: BLE001
            expanded = ""
        if expanded and expanded.strip():
            q = expanded.strip()
    q = " ".join(q.split())
    if not q:
        return raw
    if normalize(q) == normalize(raw):
        return raw
    return q[0].upper() + q[1:] if q[:1].islower() else q


_AND_NEXT = re.compile(
    r"[?;]+|\s+а\s+ещё\s+|\s+и\s+ещё\s+"
    r"|\s+и\s+(?=(?:как|какой|какая|какое|какие|каких|сколько|кто|кому|когда|"
    r"куда|где|чем|почему|зачем|можно|нужно|надо)\b)",
    re.I)

# Первое знаменательное слово после вопросительного: «какая зарплата…». Эти слова слишком общие,
# чтобы по ним судить, покрыта ли часть («в какой срок» не обязано встречаться в пункте дословно).
_GENERIC_FOCUS = {
    "срок", "размер", "порядк", "дат", "день", "дней", "числ", "пункт", "услови", "правил",
}

def split_question(question: str) -> list[str]:
    """Составной вопрос («…? И ещё …?», «… и как/какая …») делим на части; одна часть — пустой список."""
    parts = [p.strip(" ,.;") for p in _AND_NEXT.split(question or "") if p and p.strip(" ,.;")]
    parts = [p for p in parts if len(_WORD.findall(p)) >= 2]
    return parts if len(parts) >= 2 else []


_ASK_WHAT = re.compile(r"\b(?:какой|какая|какое|какие|каких|сколько)\b", re.I)


def uncovered_parts(question: str, sources: list[str]) -> list[str]:
    """Части составного вопроса, которых нет в текстах найденных пунктов (без модели).
    Если ни одна часть не покрыта, список пустой: это полное «не найдено», а не частичный ответ."""
    parts = split_question(question)
    if len(parts) < 2:
        return []
    src: set[str] = set()
    for t in sources or []:
        src.update(tokens(t or ""))
    stems = [set(tokens(p)) for p in parts]
    universe = set().union(*stems) if stems else set()
    leftover, covered = [], 0
    for p, st in zip(parts, stems):
        distinctive = (st - (universe - st)) - _GENERIC_FOCUS
        # «какая зарплата у аккаунт-менеджера»: «зарплата» нет в пункте про договор, хотя «аккаунт-менеджер» есть.
        # Срабатывает только на непосредственное слово после какой/сколько, если оно не общее («срок», «размер»).
        m = _ASK_WHAT.search(p or "")
        immediate = (tokens(p[m.end():]) or [None])[0] if m else None
        if immediate and immediate not in _GENERIC_FOCUS and immediate in distinctive and immediate not in src:
            leftover.append(p if p.endswith("?") else p + "?")
            continue
        if (distinctive or st) & src:
            covered += 1
        else:
            leftover.append(p if p.endswith("?") else p + "?")
    if not leftover or covered == 0:
        return []
    return leftover[:3]
