"""Блок C: повторный поиск по переформулировке дешевле основного, настройки с безопасными значениями."""
from __future__ import annotations

from app.config import Settings
from tests.test_dialog import svc  # noqa: F401


def test_defaults_keep_quantization_off_and_rewrite_cheaper():
    s = Settings()
    assert s.reranker_quantize is False  # int8 ломал каверзный D01b
    assert 0 < s.rewrite_rerank_top_n < s.rerank_top_n
    assert s.rewrite_max_queries >= 1 and s.rewrite_early_exit is True


def test_search_top_n_limits_reranked_pairs(svc):  # noqa: F811
    q = "Сколько суточных положено в командировке по России?"
    full = svc.searcher.search(q, None, route=False)
    few = svc.searcher.search(q, None, route=False, top_n=2)
    assert few.stats["reranked"] <= 2
    assert full.stats["reranked"] >= few.stats["reranked"]
