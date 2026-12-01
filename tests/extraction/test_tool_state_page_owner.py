"""A ToolState sees only the page context it set itself (a flaky gate failure, 2026-11-30).

The page being extracted lives in a context variable tagged with its owner. The owner was ``id(state)``, and Python reuses an ``id``
once the object is freed: a later test's state could inherit the page 7 an earlier one left set, and
``test_register_term_without_context_has_no_snippet`` failed in whichever xdist worker allocated the unlucky address.
"""
from __future__ import annotations

import gc
from types import SimpleNamespace

from app.modules.term_extractor.tools import ToolState


def _state() -> ToolState:
    return ToolState(store=SimpleNamespace(), schema=SimpleNamespace(), services=SimpleNamespace())  # type: ignore[arg-type]


def test_owner_tokens_are_never_reused_even_when_the_objects_are_freed():
    seen: set[int] = set()
    for _ in range(3000):
        state = _state()
        assert state._owner not in seen
        seen.add(state._owner)
        del state                                    # freed at once (reference counting): its address is free to be reused
    gc.collect()


def test_a_new_state_does_not_see_the_page_a_freed_one_left_in_the_context():
    old = _state()
    old.set_page_context("a.pdf", 7, "text of page 7")
    del old                                          # never cleared, as a test that fails half way leaves it
    for _ in range(3000):                            # most of these are given the freed object's address in turn
        fresh = _state()
        assert fresh.page_context() == (None, None) and fresh.page_text() is None
        del fresh


def test_two_live_states_keep_their_own_pages():
    first, second = _state(), _state()
    first.set_page_context("a.pdf", 3)
    assert first.page_context() == ("a.pdf", 3)
    assert second.page_context() == (None, None)       # nothing shared across states except the paper name it was told
