"""Operator commands work from a bare ``kubectl exec`` (pilot finding 7, 2026-11-30).

A process started by ``kubectl exec`` has the container's own environment, not what the image supervisor gives the app (the values
of ``/etc/fair2wise/profile.json``). ``f2w-library-backfill`` failed there without ``F2W_LIBRARY_DIR`` and logged request URLs.
These tests run it with only the profile present, in process and in a bare subprocess (``env -i``), and check that nothing it logs or
prints carries a URL. The documented console scripts and what each needs from a bare exec are pinned in ``DOCUMENTED_SCRIPTS``.
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import subprocess
import sys
import tomllib
from typing import Any

import pytest

from app.modules.commands import backfill_library_metadata as cli
from app.modules.commands.profile_env import apply_profile_environment, profile_environ
from app.modules.library.backfill import BackfillAbort
from app.modules.url_scrub import HTTP_CLIENT_LOGGERS, UrlScrubFilter, scrub_urls

REPO = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def _isolated_process_state(monkeypatch):
    """The commands complete ``os.environ`` from the profile and put a URL filter on the root log handlers: undo both after each test.

    (Without this a worker process would keep ``F2W_DEPLOYMENT_PROFILE=cluster`` and a filter that rewrites every later test's URLs.)
    """
    monkeypatch.setattr(os, "environ", os.environ.copy())
    levels = {name: logging.getLogger(name).level for name in HTTP_CLIENT_LOGGERS}
    yield
    for name, level in levels.items():
        logging.getLogger(name).setLevel(level)
    for logger in (logging.getLogger(), logging.getLogger("f2w.output")):
        for handler in logger.handlers:
            for item in [f for f in handler.filters if isinstance(f, UrlScrubFilter)]:
                handler.removeFilter(item)


def _library(root: Path) -> Path:
    lib = root / "library"
    (lib / "rsoxs").mkdir(parents=True)
    rows = [{"doi": "https://doi.org/10.1/a", "arxiv_id": None, "title": "Paper a", "abstract": None,
             "pdf_path": "papers/rsoxs/2020/a.pdf", "pdf_sha256": "a"}]
    (lib / "rsoxs" / "manifest.json").write_text(json.dumps({"corpus": "rsoxs", "papers": rows}), encoding="utf-8")
    return lib


def _profile(path: Path, library: Path) -> Path:
    path.write_text(json.dumps({"env": {"F2W_LIBRARY_DIR": str(library), "F2W_WORKDIR": str(path.parent / "state")},
                                "locked_env": {"F2W_DEPLOYMENT_PROFILE": "cluster"}}), encoding="utf-8")
    return path


def test_the_dry_run_finds_the_library_from_the_profile_alone(tmp_path, monkeypatch, capsys):
    lib = _library(tmp_path)
    monkeypatch.delenv("F2W_LIBRARY_DIR", raising=False)
    monkeypatch.setenv("F2W_PROFILE_FILE", str(_profile(tmp_path / "profile.json", lib)))
    assert cli.main(["--dry-run"]) == cli.EXIT_OK
    report = json.loads(capsys.readouterr().out)
    assert report["counts"]["would_fetch"] == 1


def test_a_variable_that_is_set_beats_the_profile(tmp_path, monkeypatch):
    lib = _library(tmp_path)
    monkeypatch.setenv("F2W_PROFILE_FILE", str(_profile(tmp_path / "profile.json", lib)))
    monkeypatch.setenv("F2W_LIBRARY_DIR", "/somewhere/else")
    monkeypatch.setenv("F2W_WORKDIR", "")   # blank counts as not set
    apply_profile_environment()
    assert os.environ["F2W_LIBRARY_DIR"] == "/somewhere/else"
    assert os.environ["F2W_WORKDIR"].endswith("state")
    assert os.environ["F2W_DEPLOYMENT_PROFILE"] == "cluster"      # locked_env too, as the supervisor applies it


def test_a_missing_or_unreadable_profile_changes_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv("F2W_PROFILE_FILE", str(tmp_path / "absent.json"))
    assert profile_environ({"A": "1", "F2W_PROFILE_FILE": str(tmp_path / "absent.json")}) == {"A": "1", "F2W_PROFILE_FILE": str(tmp_path / "absent.json")}
    (tmp_path / "bad.json").write_text("not json", encoding="utf-8")
    assert profile_environ({"F2W_PROFILE_FILE": str(tmp_path / "bad.json")}) == {"F2W_PROFILE_FILE": str(tmp_path / "bad.json")}


def test_a_bare_subprocess_with_only_the_profile_present_runs_the_backfill(tmp_path):
    lib = _library(tmp_path)
    profile = _profile(tmp_path / "profile.json", lib)
    bare = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "F2W_PROFILE_FILE": str(profile), "PYTHONPATH": str(REPO),
            "PYTHONDONTWRITEBYTECODE": "1"}   # what kubectl exec gives: no F2W_LIBRARY_DIR, nothing from the supervisor
    run = subprocess.run([sys.executable, "-c", "import sys; from app.modules.commands.backfill_library_metadata import main; sys.exit(main(['--dry-run']))"],
                         env=bare, capture_output=True, text=True, timeout=180, cwd=str(tmp_path))
    assert run.returncode == 0, run.stdout + run.stderr
    assert json.loads(run.stdout)["counts"]["would_fetch"] == 1
    assert "://" not in run.stdout + run.stderr


def test_without_a_library_anywhere_the_error_names_the_variable_not_a_path(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("F2W_LIBRARY_DIR", raising=False)
    monkeypatch.setenv("F2W_PROFILE_FILE", str(tmp_path / "absent.json"))
    assert cli.main(["--dry-run"]) == cli.EXIT_STOPPED
    assert "F2W_LIBRARY_DIR" in capsys.readouterr().out


def test_nothing_an_apply_run_logs_or_prints_carries_a_url(tmp_path, monkeypatch, capsys, caplog):
    lib = _library(tmp_path)
    monkeypatch.setenv("F2W_LIBRARY_DIR", str(lib))

    def noisy_fetcher(**kwargs: Any):  # noqa: ANN401 - the real factory's keyword surface
        def fetch(doi: str) -> dict[str, Any] | None:
            # what the HTTP client library logs for one request, and what a failing one says
            logging.getLogger("httpx").info('HTTP Request: GET https://api.openalex.org/works/doi:%s "HTTP/1.1 200 OK"', doi)
            logging.getLogger("urllib3").info("Starting new HTTPS connection (1): export.arxiv.org:443")
            logging.getLogger("f2w.test").warning("lookup failed for https://api.openalex.org/works?filter=doi:%s (host='api.openalex.org')", doi)
            raise BackfillAbort("openalex_quota")
        return fetch

    monkeypatch.setattr(cli, "openalex_fetcher", noisy_fetcher)
    with caplog.at_level(logging.DEBUG):
        cli.main(["--apply", "--limit", "1", "--delay", "0"])
    printed = capsys.readouterr()
    everything = "\n".join([printed.out, printed.err, *(record.getMessage() for record in caplog.records)])
    assert "://" not in everything and "api.openalex.org" not in everything and "export.arxiv.org" not in everything, everything
    assert "[url]" in everything or "host=[host]" in everything or "lookup failed" in everything     # the warning survived, scrubbed


@pytest.mark.parametrize("text", [
    "GET https://api.openalex.org/works?filter=doi:10.1/a?api_key=SECRET",
    "HTTPSConnectionPool(host='api.openalex.org', port=443): Max retries exceeded with url: /works/doi:10.1/a",
    "see wss://stream.example.org/events and tiled://graphql",
])
def test_scrub_urls_removes_urls_hosts_and_request_paths(text):
    out = scrub_urls(text)
    for needle in ("://", "api.openalex.org", "/works", "SECRET", "stream.example.org"):
        assert needle not in out, out


# -- every documented operator command, from a bare exec -------------------------------------------------------------------------

#: The fourteen ``[project.scripts]`` commands and what each needs from a bare ``kubectl exec`` (no supervisor environment).
#: ``profile``: resolves its directories from the image profile (``apply_profile_environment``); ``args``: every directory is an
#: argument or fixed inside the image, nothing to resolve; ``service``: runs as its own service (the supervisor starts it, an
#: operator does not run it by exec); ``secrets``: needs only a key or e-mail the pod's own environment carries.
DOCUMENTED_SCRIPTS = {
    "f2w-library-backfill": "profile",
    "f2w-library-import": "profile",
    "f2w-doctor": "profile",
    "f2w-kg-adopt": "args",
    "f2w-kg-snapshot": "args",
    "f2w-kg-release": "args",
    "f2w-repair-corpus": "args",
    "f2w-fetch-kg": "args",
    "f2w-corpus-qa": "args",
    "f2w-harvest": "secrets",
    "f2w-download-pdfs": "secrets",
    "f2w-paper-finder": "secrets",
    "f2w-run": "secrets",
    "f2w-tiled-server": "service",
}


def test_the_documented_scripts_are_exactly_the_project_scripts():
    scripts = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))["project"]["scripts"]
    assert set(scripts) == set(DOCUMENTED_SCRIPTS)


@pytest.mark.parametrize("script", sorted(name for name, need in DOCUMENTED_SCRIPTS.items() if need == "profile"))
def test_a_command_that_resolves_directories_applies_the_profile_first(script):
    module = {"f2w-library-backfill": "backfill_library_metadata", "f2w-library-import": "library_import",
              "f2w-doctor": "doctor"}[script]
    text = (REPO / "app" / "modules" / "commands" / f"{module}.py").read_text(encoding="utf-8")
    assert "apply_profile_environment()" in text or "profile_environ(" in text, f"{script} does not read the image profile"


@pytest.mark.parametrize("script", sorted(name for name, need in DOCUMENTED_SCRIPTS.items() if need == "args"))
def test_a_command_that_takes_its_directories_as_arguments_reads_no_directory_variable(script):
    module = {"f2w-kg-adopt": "adopt_legacy_kg", "f2w-kg-snapshot": "build_kg_snapshot", "f2w-kg-release": "prepare_kg_release",
              "f2w-repair-corpus": "repair_corpus", "f2w-corpus-qa": "corpus_qa", "f2w-fetch-kg": "fetch_kg"}[script]
    text = (REPO / "app" / "modules" / "commands" / f"{module}.py").read_text(encoding="utf-8")
    for name in ("F2W_LIBRARY_DIR", "F2W_WORKDIR", "F2W_KG_RELEASE_DIR", "LIBRARY_DIR_ENV"):
        assert name not in text, f"{script} reads {name}: it would need the image profile under kubectl exec"
