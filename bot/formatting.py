"""Ответ docagent в текст для Telegram: ответ, источники, ответственный. Без эмодзи.

Ход расследования в сообщение не попадает: в чате только итог. Markdown модели переводится в HTML Telegram или очищается до обычного текста.
"""
from __future__ import annotations

import html
import re

TG_LIMIT = 4096
_QUOTE_MAX = 400
_VARIANT_MAX = 500


def _cut(text: str, n: int) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= n else text[: n - 1].rstrip() + "…"


def _owner_line(owner: dict | None) -> str:
    if not owner:
        return ""
    who = ", ".join(p for p in (owner.get("role"), owner.get("full_name"), owner.get("contact")) if p)
    return f"Ответственный: {who}" if who else ""


def _link(c: dict, base: str) -> str:
    link = c.get("link") or ""
    return f"{base.rstrip('/')}{link}" if link and base else ""


def _citations(cites: list[dict], base: str) -> str:
    if not cites:
        return ""
    lines = ["Источники:"]
    for c in cites:
        line = f"[{c.get('n', '')}] {c.get('ref', '')}\n«{_cut(c.get('quote', ''), _QUOTE_MAX)}»"
        url = _link(c, base)
        if url:
            line += f"\n{url}"
        lines.append(line)
    return "\n".join(lines)


def _escalation(esc: dict | None) -> str:
    if not esc:
        return ""
    how = "письмо отправлено" if esc.get("delivery") == "smtp" else "письмо сохранено в исходящих"
    return f"Запрос ГН-{esc.get('id')}: {esc.get('to')}, копия {esc.get('cc')} ({how})."


def _glossary(items: list[dict] | None) -> str:
    if not items:
        return ""
    return "Сокращения: " + "; ".join(f"{g['abbr']} — {g['full']}" for g in items)


def _short_ref(i: dict) -> str:
    no = i.get("label") or i.get("clause_no")
    return f"п. {no}" if no else (i.get("ref") or "")


def investigation_brief(inv: dict | None) -> str:
    """Ход работы по строке на стадию: улики, сверка, вердикт."""
    if not inv:
        return ""
    ev, ch, vd = inv.get("evidence") or {}, inv.get("check") or {}, inv.get("verdict") or {}
    refs = [_short_ref(i) for i in ev.get("items") or [] if i.get("role") in ("cited", "conflict", "variant")][:4]
    summary = str(ev.get("summary") or "")
    lines = ["Ход работы"]
    lines.append("Улики: " + (", ".join(refs) + (f" ({summary[:1].lower() + summary[1:]})" if summary else "")
                              if refs else summary))
    if ch.get("summary"):
        lines.append("Сверка: " + _cut(str(ch["summary"]), 220))
    v = str(vd.get("title") or "")
    if vd.get("confidence_label"):
        v += f", уверенность {vd['confidence_label']}"
    if v:
        lines.append("Вердикт: " + v)
    return "\n".join(lines)


def can_simplify(data: dict | None) -> bool:
    if not data or data.get("escalation") or data.get("escalated"):
        return False
    if data.get("can_simplify") is True:
        return bool(data.get("answer_id"))
    return (data.get("mode") == "confident" and bool(data.get("citations"))
            and data.get("answer_kind") != "quote_only" and bool(data.get("answer_id")))


def format_simplified(data: dict, base_url: str = "") -> str:
    parts = ["Тот же ответ, простыми словами:", str(data.get("text") or "").strip()]
    if data.get("advice"):
        parts.append(f"Что делать: {data['advice']}")
    parts.append(_citations(data.get("citations") or [], base_url))
    parts.append(_glossary(data.get("glossary")))
    return "\n\n".join(p for p in parts if p)


def format_answer(data: dict, base_url: str = "") -> str:
    mode = data.get("mode")
    parts: list[str] = []
    if data.get("notice"):
        parts.append(str(data["notice"]).strip())
    parts.append(str(data.get("text") or "").strip())
    if mode == "confident":
        if data.get("advice"):
            parts.append(f"Что делать: {data['advice']}")
        parts.append(_citations(data.get("citations") or [], base_url))
        parts += list(data.get("warnings") or [])
        parts.append(_glossary(data.get("glossary")))
        parts.append(_escalation(data.get("escalation")))
    elif mode == "uncertain":
        variants = data.get("variants") or []
        if variants:
            lines = ["Возможные пункты:"]
            for i, v in enumerate(variants, 1):
                lines.append(f"{i}. {v.get('ref', '')}\n{_cut(v.get('text', ''), _VARIANT_MAX)}")
            parts.append("\n".join(lines))
        parts.append(_owner_line(data.get("owner")))
        parts.append(_escalation(data.get("escalation")))
    elif mode == "by_division":
        for sec in data.get("sections") or []:
            block = [sec.get("division_name", "")]
            if sec.get("mode") == "confident":
                block.append(str(sec.get("text") or "").strip())
                block.append(_citations(sec.get("citations") or [], base_url))
            elif sec.get("mode") == "uncertain" and sec.get("variants"):
                block.append("Однозначного пункта нет, ближайший: " + sec["variants"][0].get("ref", ""))
            else:
                block.append("В регламенте этого подразделения ответа нет.")
            parts.append("\n".join(b for b in block if b))
        parts.append(_glossary(data.get("glossary")))
        parts.append(_escalation(data.get("escalation")))
    elif mode == "faq":
        f = data.get("faq") or {}
        parts.append(f"{f.get('label', 'Разъяснение службы качества')} от {f.get('created_at', '')}. "
                     "В самих регламентах этого ответа нет.")
        parts += list(data.get("warnings") or [])
    elif mode in ("refused", "offtopic", "clarify"):
        # Только текст: без источников, вариантов и ответственного.
        return parts[-1]
    else:
        parts += list(data.get("warnings") or [])
        parts.append(_escalation(data.get("escalation")))
        if not data.get("escalation"):
            parts.append(_owner_line(data.get("owner")))
    # блок «Ход работы» в Telegram не отправляем: пользователь видит только итог
    return "\n\n".join(p for p in parts if p)


def split_message(text: str, limit: int = TG_LIMIT - 96) -> list[str]:
    """Режет длинный текст по абзацам и строкам под лимит Telegram."""
    text = text.strip()
    if len(text) <= limit:
        return [text] if text else []
    out: list[str] = []
    rest = text
    while len(rest) > limit:
        cut = max(rest.rfind("\n\n", 0, limit), rest.rfind("\n", 0, limit), rest.rfind(" ", 0, limit))
        if cut < limit // 2:
            cut = limit
        out.append(rest[:cut].strip())
        rest = rest[cut:].strip()
    if rest:
        out.append(rest)
    return out


_CODE_RE = re.compile(r"`([^`]+)`")
_BOLD_RE = re.compile(r"\*\*(.+?)\*\*")
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+)$")
_UL_RE = re.compile(r"^(\s*)[-*+]\s+(.+)$")
_OL_RE = re.compile(r"^(\s*)\d+[.)]\s+(.+)$")


def _structure_markdown(text: str) -> str:
    """Заголовки # и списки - / 1. приводятся к виду, удобному для Telegram."""
    lines: list[str] = []
    for line in (text or "").splitlines():
        m = _HEADING_RE.match(line)
        if m:
            lines.append(f"**{m.group(2).strip()}**")
            continue
        m = _UL_RE.match(line)
        if m:
            lines.append(f"{m.group(1)}• {m.group(2)}")
            continue
        m = _OL_RE.match(line)
        if m:
            lines.append(f"{m.group(1)}• {m.group(2)}")
            continue
        lines.append(line)
    return "\n".join(lines)


def to_telegram_plain(text: str) -> str:
    """Убирает markdown, оставляя обычный текст без тегов."""
    structured = _structure_markdown(text)
    structured = _CODE_RE.sub(r"\1", structured)
    structured = _BOLD_RE.sub(r"\1", structured)
    return structured


def to_telegram_html(text: str) -> str:
    """Экранирует HTML и переводит markdown в теги Telegram: ** → <b>, ` → <code>, # → <b>, списки → «• »."""
    structured = _structure_markdown(text)
    placeholders: list[str] = []

    def _hold_code(m: re.Match[str]) -> str:
        placeholders.append(html.escape(m.group(1), quote=False))
        return f"\x00C{len(placeholders) - 1}\x00"

    held = _CODE_RE.sub(_hold_code, structured)
    escaped = html.escape(held, quote=False)
    escaped = _BOLD_RE.sub(lambda m: f"<b>{m.group(1)}</b>", escaped)
    for i, code in enumerate(placeholders):
        escaped = escaped.replace(f"\x00C{i}\x00", f"<code>{code}</code>")
    return escaped
