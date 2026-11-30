"""A long paper is searched as fast per page as a short one (pilot 2026-11-30: Find supporting text sat at "0 of 9 papers").

Every term and relation of a paper walks all its pages in order. The per-page index cache held 512 pages, so a paper of more pages
missed on every access: a 600-page book cost 4.5 s per term (and as much per relation) instead of 18 ms. The tests count cache
misses, not seconds, so they do not depend on the machine.
"""
from __future__ import annotations

import pytest

from app.modules.term_extractor import passages as P

PAGES = 700   # more than the old cache of 512


def _book(n: int = PAGES) -> list[str]:
    return [f"Page {i}. The karyotype of species number {i} was described here in a sentence long enough to stand alone as a passage "
            f"of the paper, with the diploid number {40 + i % 20}." for i in range(n)]


@pytest.fixture(autouse=True)
def _clean_caches():
    P.clear_page_caches()
    yield
    P.clear_page_caches()


def test_the_page_index_cache_is_larger_than_any_paper_searched():
    assert P.PAGE_INDEX_CACHE_SIZE >= 4 * 512
    assert P.page_index.cache_info().maxsize == P.PAGE_INDEX_CACHE_SIZE


def test_a_second_search_of_a_long_book_builds_no_page_index():
    pages = _book()
    P.best_passages(pages, "karyotype", limit=2)
    first = P.page_index.cache_info()
    assert first.misses >= PAGES                       # every page indexed once
    P.best_passages(pages, "diploid number", limit=2)
    P.locate_relation_evidence(pages, "karyotype", "diploid number", "book.pdf")
    second = P.page_index.cache_info()
    assert second.misses == first.misses, (first, second)   # the later term and the relation hit the cache on every page
    assert second.hits > first.hits


def test_the_caches_are_dropped_at_the_end_of_a_paper():
    P.best_passages(_book(30), "karyotype", limit=2)
    assert P.page_index.cache_info().currsize > 0
    P.clear_page_caches()
    assert P.page_index.cache_info().currsize == 0
    assert P._page_words.cache_info().currsize == 0
