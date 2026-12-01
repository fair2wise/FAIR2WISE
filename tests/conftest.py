import os
import sys
from pathlib import Path

import pytest

os.environ.setdefault("KG_RAG_RETRIEVAL_BACKEND", "lexical")
os.environ["KG_RAG_GRAPH_SOURCE"] = "json"
os.environ.setdefault("KG_RAG_FORCE_CPU", "1")
os.environ.setdefault("MPLCONFIGDIR", "/private/tmp/matplotlib-codex")
# Isolated missing indexes so unit tests do not pick up a local gold/ops index.
os.environ.setdefault("HYBRID_RAG_LITERATURE_INDEX", "/tmp/fair2wise-missing-lit-index")
os.environ.setdefault("HYBRID_RAG_OPS_INDEX", "/tmp/fair2wise-missing-ops-index")
os.environ.setdefault("F2W_SOURCE_RAG", "0")
os.environ.setdefault("F2W_LIVE_TILED", "0")
# Free-model policy (owner decision 2026-11-09): the suite's allowlist is the real one plus the fake model ids
# the fakes use ("m", "test", "fake-judge", ...), so no test needs a real id; tests/test_model_policy.py reads
# the real file explicitly. The helper agents' model calls are opt-in (F2W_HELPER_AGENT_LLM); the legacy-parity
# suites (routing/debate goldens, frozen UI contract) fake the model, so they run with the flag on, and
# tests/runtime/test_helper_llm_opt_in.py covers the default-off path.
os.environ.setdefault("F2W_MODEL_POLICY_FILE",
                      str(Path(__file__).resolve().parent / "fixtures" / "model_policy_test_allowlist.json"))
os.environ.setdefault("F2W_HELPER_AGENT_LLM", "1")


@pytest.fixture(autouse=True)
def _arxiv_limiter_never_sleeps_for_real():
    """The process-wide arXiv limiter (``legacy_download.ARXIV_LIMITER``, 3 s between requests) is replaced per test
    by a fresh one on a fake clock, so no test waits for real and no test inherits another's last-request time.
    A test of the spacing itself injects its own ``RateLimiter``. Only acts once the module is imported.
    (No ``monkeypatch`` here: requesting it from an autouse fixture would reorder other fixtures' teardown.)"""
    ld = sys.modules.get("app.modules.literature.legacy_download")
    if ld is None:
        yield
        return
    clock = [0.0]

    def sleep(seconds: float) -> None:
        clock[0] += seconds

    original = ld.ARXIV_LIMITER
    ld.ARXIV_LIMITER = ld.RateLimiter(ld.ARXIV_MIN_INTERVAL_SECONDS, clock=lambda: clock[0], sleep=sleep)
    try:
        yield
    finally:
        ld.ARXIV_LIMITER = original


@pytest.fixture(autouse=True)
def _url_scrub_does_not_outlive_its_test():
    """An operator command's ``main()`` calls ``install_url_scrub()``: a filter on the root and ``f2w.output`` handlers that
    rewrites every URL to ``[url]``, and a raised level on the HTTP client loggers. Both are process-wide, so a test that ran
    such a command leaked them into later tests of the same xdist worker (``tests/snapshots/test_reconcile_cli.py`` then read
    ``[url]`` for a target). Undo both after every test. (No ``monkeypatch``, as above.)"""
    import logging

    from app.modules.url_scrub import HTTP_CLIENT_LOGGERS, UrlScrubFilter

    levels = {name: logging.getLogger(name).level for name in HTTP_CLIENT_LOGGERS}
    yield
    for name, level in levels.items():
        logging.getLogger(name).setLevel(level)
    for logger in (logging.getLogger(), logging.getLogger("f2w.output")):
        for handler in logger.handlers:
            for item in [f for f in handler.filters if isinstance(f, UrlScrubFilter)]:
                handler.removeFilter(item)


def pytest_collection_modifyitems(config, items):
    """The one ``docling`` marker (registered in pytest.ini): ``@pytest.mark.docling`` tags a test that imports Docling;
    ``@pytest.mark.docling(weights=True)`` also needs the model weights and is skipped without
    ``F2W_DOCLING_ARTIFACTS_PATH`` (``weights="ocr"`` additionally needs the three OCR checkpoints on disk)."""
    have_env = bool(os.environ.get("F2W_DOCLING_ARTIFACTS_PATH"))
    ocr_ok = None
    for item in items:
        marker = item.get_closest_marker("docling")
        want = marker.kwargs.get("weights") if marker else None
        if not want:
            continue
        if want == "ocr":
            if ocr_ok is None:
                from app.modules.vision.docling_ocr import weights_available  # imports nothing heavy

                ocr_ok = weights_available()
            if not ocr_ok:
                item.add_marker(pytest.mark.skip(reason="Docling OCR model weights not available "
                                                        "(RapidOcr/ under $F2W_DOCLING_ARTIFACTS_PATH)"))
        elif not have_env:
            item.add_marker(pytest.mark.skip(reason="Docling model weights not available"))


@pytest.fixture(scope="session")
def docling_parser():
    """One ``DoclingParser`` per worker: it builds its ``DocumentConverter`` (layout and table models) on first use and
    keeps it, so the weight-needing tests load the models once instead of once per test. Only requested by tests marked
    ``docling(weights=True)``, which are skipped (and never build it) without the weights."""
    from app.modules.literature.parsers import DoclingParser

    return DoclingParser()


@pytest.fixture(scope="session")
def docling_ocr_engine():
    """One ``DoclingOcrEngine`` per worker (its converter loads the OCR checkpoints once)."""
    from app.modules.vision.docling_ocr import DoclingOcrEngine

    return DoclingOcrEngine()
