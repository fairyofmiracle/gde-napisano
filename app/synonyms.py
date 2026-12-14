"""Словарь синонимов предметной области: группы слов и сокращений, которые в вопросах и регламентах значат одно.

Файл data/synonyms.txt (путь в настройке SYNONYMS_FILE) читается как обычный текст:
    # комментарий
    руководитель проекта = РП
    спортзал = фитнес* = тренажёрный зал = фитнес-клуб
Одна строка = одна группа, слова и фразы через «=». Первое слово в строке главное: к нему приводятся остальные.
Звёздочка в конце слова значит «любое окончание» (компенс* найдёт компенсация, компенсируют, компенсировать).
Регистр и форма слова не важны («тренажёрном зале» найдёт «тренажёрный зал»).

Где используется: расширение запроса для поиска по словам (BM25) и сравнение вопроса с базой разъяснений.
Файл перечитывается сам при изменении, перезапуск не нужен. Проверить файл: python -m app.synonyms data/synonyms.txt
"""
from __future__ import annotations

import logging
import re
import sys
import threading
from dataclasses import dataclass
from pathlib import Path

from app.text import _STOP, _WORD_RE, normalize, stem

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Term:
    text: str                      # как записано в файле (без звёздочек)
    parts: tuple[tuple[str, int], ...]  # (основа слова, режим: 0 точно, 1 любое окончание, 2 до двух лишних букв)

    def matches_at(self, stems: list[str], i: int) -> int:
        """Длина совпадения (в словах), если фраза начинается с позиции i, иначе 0."""
        n = len(self.parts)
        if i + n > len(stems):
            return 0
        for (base, mode), st in zip(self.parts, stems[i:i + n]):
            if mode == 0:
                ok = st == base
            elif mode == 1:
                ok = st.startswith(base)
            else:  # обычное слово: основа + до двух букв окончания («зал» → «зале»)
                ok = st == base or (st.startswith(base) and len(st) - len(base) <= 2)
            if not ok:
                return 0
        return n

    @property
    def plain(self) -> bool:
        return not any(m == 1 for _, m in self.parts)


@dataclass(frozen=True)
class Group:
    terms: tuple[Term, ...]

    @property
    def canonical(self) -> str:
        return self.terms[0].text

    @property
    def full_form(self) -> str:
        """Самая длинная формулировка группы: «техническая дирекция», а не «тд»,
        даже если в словаре аббревиатура записана первой."""
        return max(self.terms, key=lambda term: (len(term.text), len(term.parts))).text


def _parse_term(raw: str) -> Term | None:
    words, parts = [], []
    for w in re.split(r"\s+", raw.strip()):
        star = w.endswith("*")
        abbr = len(w.rstrip("*")) >= 2 and w.rstrip("*").isupper()  # РП, ТКП, SS: только точное совпадение
        toks = _WORD_RE.findall(normalize(w.rstrip("*")))
        for t in toks:
            if t in _STOP:
                continue
            if star:
                parts.append((t, 1))
            elif abbr or len(t) < 3:
                parts.append((stem(t), 0))
            else:
                parts.append((stem(t), 2))
            words.append(t)
    if not parts:
        return None
    return Term(" ".join(normalize(raw.replace("*", "")).split()), tuple(parts))


def parse(text: str) -> tuple[list[Group], list[str]]:
    groups, warnings = [], []
    for no, line in enumerate(text.splitlines(), 1):
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        terms = [t for t in (_parse_term(x) for x in line.split("=")) if t]
        if len(terms) < 2:
            warnings.append(f"строка {no}: в группе меньше двух слов, пропущена: {line[:60]}")
            continue
        groups.append(Group(tuple(terms)))
    return groups, warnings


class Synonyms:
    def __init__(self, path: Path | None = None) -> None:
        self.path = Path(path) if path else None
        self.groups: list[Group] = []
        self._mtime = None
        self._lock = threading.Lock()
        self._reload(force=True)

    def _reload(self, force: bool = False) -> None:
        if not self.path:
            return
        try:
            mtime = self.path.stat().st_mtime
        except OSError:
            if force:
                log.info("Словарь синонимов %s не найден: работаю без него", self.path)
            self.groups, self._mtime = [], None
            return
        if not force and mtime == self._mtime:
            return
        with self._lock:
            try:
                groups, warnings = parse(self.path.read_text(encoding="utf-8-sig"))
            except Exception as e:  # битый файл не должен ронять поиск: остаётся прежняя версия
                log.warning("словарь синонимов не прочитан: %s", type(e).__name__)
                return
            for w in warnings:
                log.warning("словарь синонимов: %s", w)
            self.groups, self._mtime = groups, mtime
            log.info("Словарь синонимов: %d групп", len(groups))

    def __len__(self) -> int:
        self._reload()
        return len(self.groups)

    def _words(self, text: str) -> tuple[list[str], list[int], list[str]]:
        """Слова текста, позиции значимых слов и их основы (служебные слова пропускаем)."""
        words = _WORD_RE.findall(normalize(text))
        idx = [i for i, w in enumerate(words) if w not in _STOP]
        return words, idx, [stem(words[i]) for i in idx]

    def find(self, text: str) -> list[tuple[Group, int, int, int]]:
        """Совпадения: (группа, номер слова-начала, длина в значимых словах, номер совпавшего термина).
        На одном месте берётся самое длинное совпадение, группа в тексте считается один раз на место."""
        self._reload()
        if not self.groups or not text:
            return []
        _, _, stems = self._words(text)
        found, used = [], set()
        for i in range(len(stems)):
            if i in used:
                continue
            best = None
            for g in self.groups:
                for ti, t in enumerate(g.terms):
                    n = t.matches_at(stems, i)
                    if n and (best is None or n > best[2]):
                        best = (g, i, n, ti)
            if best:
                found.append(best)
                used.update(range(i, i + best[2]))
        return found

    def bm25_extra(self, text: str, limit: int = 8) -> str:
        """Дополнительные слова для поиска по словам: остальные записи найденных групп (без звёздочек)."""
        out, have = [], set(self._words(text)[2])
        for g, _, _, ti in self.find(text):
            for k, t in enumerate(g.terms):
                if k == ti or not t.plain:
                    continue
                if all(b in have for b, _ in t.parts):
                    continue
                if t.text not in out:
                    out.append(t.text)
        return " ".join(out[:limit])

    def canonical(self, text: str) -> str:
        """Текст, где найденные слова и фразы заменены главным словом группы (для сравнения вопросов)."""
        matches = self.find(text)
        words, idx, _ = self._words(text)
        if not matches:
            return " ".join(words)
        repl = {}
        for g, i, n, _ in matches:
            repl[idx[i]] = (idx[i + n - 1], g.canonical)
        out, k = [], 0
        while k < len(words):
            if k in repl:
                end, canon = repl[k]
                out.append(canon)
                k = end + 1
            else:
                out.append(words[k])
                k += 1
        return " ".join(out)

    def expand(self, text: str) -> str:
        """Как canonical, но подставляется полная формулировка группы (не аббревиатура)."""
        matches = self.find(text)
        words, idx, _ = self._words(text)
        if not matches:
            return " ".join(words)
        repl = {}
        for g, i, n, _ in matches:
            repl[idx[i]] = (idx[i + n - 1], g.full_form)
        out, k = [], 0
        while k < len(words):
            if k in repl:
                end, form = repl[k]
                out.append(form)
                k = end + 1
            else:
                out.append(words[k])
                k += 1
        return " ".join(out)


def main(argv: list[str]) -> int:
    path = Path(argv[1] if len(argv) > 1 else "data/synonyms.txt")
    groups, warnings = parse(path.read_text(encoding="utf-8-sig"))
    for g in groups:
        print(" = ".join(t.text + ("*" if not t.plain else "") for t in g.terms))
    print(f"\nГрупп: {len(groups)}")
    for w in warnings:
        print("ВНИМАНИЕ:", w)
    return 1 if warnings else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
