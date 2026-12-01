"""The publish path end to end, with the real step scripts and a fake daemon and registry (tests/ci/dryrun/bin).

What runs: the `run:` scripts of the `publish` and `publish-als-prod` jobs of publish-image.yml, in order, in a scratch
checkout, with `docker`, `gh` and `sha256sum` answered by the shims and `python3` by this interpreter. The tested archives
are tiny synthetic docker-save tars; the release manifests are built by release_manifest.py from matching check reports.
Covered: both forms the daemon may give a loaded image's id (the config digest, or another digest: v0.1.1), both load
orders, the login before any push, the immutable per-platform tags, the index, the semver tags, the three channel moves,
the publication and promotion records, and the diagnostics step on a refused archive.
Not covered, by construction: GHCR itself (login, push, imagetools against a real registry), package creation, visibility.
"""
from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
from pathlib import Path
from typing import Any, Dict, List

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts" / "ci"))
import release_manifest as rm  # noqa: E402

BIN = REPO / "tests" / "ci" / "dryrun" / "bin"
WORKFLOW = REPO / ".github" / "workflows" / "publish-image.yml"
IMAGE_REPOSITORY = "ghcr.io/fair2wise/fair2wise"
ARCHES = ("amd64", "arm64")
SEMVER = "v0.1.2"


def _head() -> str:
    proc = subprocess.run(["git", "-C", str(REPO), "rev-parse", "HEAD"], capture_output=True, text=True)
    return proc.stdout.strip() if proc.returncode == 0 else ""


needs_git = pytest.mark.skipif(not _head(), reason="the release manifest needs a git checkout")


def _sha(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _labels(variant: str, commit: str) -> Dict[str, str]:
    return {"f2w.profile": variant, "f2w.base_path": "/fair2wise", "f2w.tiled_mode": rm.TILED_MODE[variant],
            "org.opencontainers.image.revision": commit, "org.opencontainers.image.title": "fair2wise"}


def _layers(arch: str, variant: str, extra: int = 0) -> List[str]:
    base = [_sha(f"{arch}-base-{i}".encode()) for i in range(3)]
    return base + [_sha(f"{arch}-{variant}-top".encode())] + [_sha(f"{arch}-{variant}-extra-{i}".encode()) for i in range(extra)]


def _archive(arch: str, commit: str, *, tamper: str = "") -> Dict[str, Any]:
    """A docker-save style tar.gz of the three variants; returns its bytes and each variant's identity."""
    buf = io.BytesIO()
    identities: Dict[str, Dict[str, Any]] = {}
    entries = []
    with tarfile.open(fileobj=buf, mode="w") as tar:
        def add(name: str, data: bytes) -> None:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        for variant in rm.VARIANTS:
            layers = _layers(arch, variant, extra=1 if tamper == variant else 0)
            config = json.dumps({"architecture": arch, "os": "linux", "config": {"Labels": _labels(variant, commit)},
                                 "rootfs": {"type": "layers", "diff_ids": layers}}, sort_keys=True).encode()
            config_digest = _sha(config)
            add(f"blobs/sha256/{config_digest[7:]}", config)
            layer_paths = []
            for layer in layers:
                add(f"blobs/sha256/{layer[7:]}", layer.encode())
                layer_paths.append(f"blobs/sha256/{layer[7:]}")
            entries.append({"Config": f"blobs/sha256/{config_digest[7:]}", "RepoTags": [f"f2w-candidate:{variant}-{arch}"],
                            "Layers": layer_paths})
            identities[variant] = {"image_id": config_digest, "rootfs_layers": _layers(arch, variant),
                                   "platform": f"linux/{arch}", "size": 1, "labels": _labels(variant, commit)}
        add("manifest.json", json.dumps(entries).encode())
    return {"bytes": gzip.compress(buf.getvalue(), compresslevel=1), "identities": identities}


def _stage(artifacts: Path, commit: str, *, tamper: str = "") -> None:
    for arch in ARCHES:
        archive = _archive(arch, commit, tamper=tamper if arch == "amd64" else "")
        images = artifacts / f"release-images-{arch}"
        images.mkdir(parents=True)
        (images / "images.tar.gz").write_bytes(archive["bytes"])
        (images / "images.tar.gz.sha256").write_text(f"{hashlib.sha256(archive['bytes']).hexdigest()}  images.tar.gz\n")
        checks = {v: {"variant": v, "passed": True, "identity": identity, "checks": []}
                  for v, identity in archive["identities"].items()}
        manifest = rm.build_manifest(root=REPO, commit=commit, ref=f"refs/tags/{SEMVER}", event="push",
                                     repository="fair2wise/FAIR2WISE", image_repository=IMAGE_REPOSITORY, run_id="1",
                                     run_attempt="1", server_url="https://github.com", checks=checks,
                                     base_images={"python:3.12-slim": "python@" + _sha(b"base")}, platform=f"linux/{arch}")
        assert manifest["candidate_ok"], manifest["problems"]
        out = artifacts / f"release-manifest-{arch}"
        out.mkdir(parents=True)
        (out / "release-manifest.json").write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")


class Job:
    """Runs one workflow job's `run:` steps in a scratch directory with the shims on PATH."""

    def __init__(self, tmp: Path, name: str, env: Dict[str, str]) -> None:
        self.cwd = tmp / name
        self.cwd.mkdir()
        (self.cwd / "scripts").symlink_to(REPO / "scripts")
        self.env = env
        wf = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
        self.steps = [s for s in wf["jobs"][name]["steps"] if s.get("run")]
        self.stderr: Dict[str, str] = {}

    def step(self, name_prefix: str, *, edit=None, expect: int = 0) -> subprocess.CompletedProcess:
        step = next(s for s in self.steps if s["name"].startswith(name_prefix))
        script = step["run"] if edit is None else edit(step["run"])
        env = dict(self.env)
        for key, value in (step.get("env") or {}).items():
            env.setdefault(key, env.get(key, str(value)))
        proc = subprocess.run(["bash", "-e", "-c", script], cwd=self.cwd, env=env, capture_output=True, text=True)
        self.stderr[step["name"]] = proc.stderr
        assert proc.returncode == expect, f"{step['name']}: exit {proc.returncode}\n{proc.stdout[-1500:]}\n{proc.stderr[-1500:]}"
        return proc

    def happy_path(self, *, edit_verify=None) -> None:
        for step in self.steps:
            if step.get("if") == "failure()":
                continue
            self.step(step["name"], edit=edit_verify if step["name"].startswith("Verify each manifest") else None)


def _env(tmp: Path, commit: str, id_form: str) -> Dict[str, str]:
    bin_dir = tmp / "bin"
    bin_dir.mkdir()
    (bin_dir / "python3").symlink_to(sys.executable)
    for tool in ("docker", "gh", "sha256sum"):
        (bin_dir / tool).symlink_to(BIN / tool)
    (tmp / "summary.md").touch()
    return {"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(tmp), "TMPDIR": str(tmp), "LANG": "C.UTF-8",
            "F2W_DRYRUN_STATE": str(tmp / "state.json"), "F2W_DRYRUN_ARTIFACTS": str(tmp / "artifacts"),
            "F2W_DRYRUN_ID_FORM": id_form, "GITHUB_RUN_ID": "1", "GITHUB_REPOSITORY": "fair2wise/FAIR2WISE",
            "GITHUB_SHA": commit, "GITHUB_ACTOR": "owner", "GITHUB_SERVER_URL": "https://github.com",
            "GITHUB_STEP_SUMMARY": str(tmp / "summary.md"), "RUNNER_TEMP": str(tmp), "IMAGE_REPOSITORY": IMAGE_REPOSITORY,
            "SEMVER": "", "GH_TOKEN": "dry-run-token-never-stored", "ACTOR": "owner", "O06_APPROVED": "true",
            "PYTHONDONTWRITEBYTECODE": "1"}


def _swap_order(script: str) -> str:
    assert script.count("for arch in amd64 arm64") == 1
    return script.replace("for arch in amd64 arm64", "for arch in arm64 amd64")


@needs_git
@pytest.mark.parametrize("id_form", ["config", "manifest"])
@pytest.mark.parametrize("order", ["amd64-first", "arm64-first"])
def test_publish_then_als_prod_end_to_end(tmp_path: Path, id_form: str, order: str) -> None:
    commit = _head()
    _stage(tmp_path / "artifacts", commit)
    env = _env(tmp_path, commit, id_form)

    publish = Job(tmp_path, "publish", env)
    publish.happy_path(edit_verify=_swap_order if order == "arm64-first" else None)
    verify_err = publish.stderr["Verify each manifest, then load and verify the images"]
    if id_form == "manifest":
        assert verify_err.count("warning") == 2 * len(rm.VARIANTS), verify_err      # every variant, two platforms: ids differ, bytes agree
    else:
        assert "warning" not in verify_err
    # the publication record travels as an artifact to the production job
    (tmp_path / "artifacts" / "release-publication").mkdir()
    for f in (publish.cwd / "publication").iterdir():
        (tmp_path / "artifacts" / "release-publication" / f.name).write_bytes(f.read_bytes())

    prod = Job(tmp_path, "publish-als-prod", env)
    prod.happy_path()
    after_prod = json.loads((tmp_path / "state.json").read_text())["calls"]
    assert after_prod[-1][:1] == ["logout"], "both branch-push jobs end logged out"

    # the release: the tag run's job on the same commit, twice (a re-run must be idempotent); git resolves the tag's
    # commit from this repository's objects, as the checkout does on the runner
    git_dir = subprocess.run(["git", "-C", str(REPO), "rev-parse", "--path-format=absolute", "--git-common-dir"],
                             capture_output=True, text=True, check=True).stdout.strip()
    tag = Job(tmp_path, "release-tag", {**env, "GIT_DIR": git_dir, "SEMVER": SEMVER})
    tag.happy_path()
    rerun = tag.step("Re-tag the commit")
    assert rerun.stdout.count("already there") == len(rm.VARIANTS)

    state = json.loads((tmp_path / "state.json").read_text())
    tags, manifests = state["tags"], state["manifests"]
    record = json.loads((publish.cwd / "publication" / "release-publication.json").read_text())
    for variant in rm.VARIANTS:
        per_arch = {arch: tags[f"{IMAGE_REPOSITORY}:sha-{commit}-{variant}-{arch}"] for arch in ARCHES}
        index = tags[f"{IMAGE_REPOSITORY}:sha-{commit}-{variant}"]
        assert {c["platform"]["architecture"]: c["digest"] for c in manifests[index]["manifests"]} == per_arch
        assert tags[f"{IMAGE_REPOSITORY}:{SEMVER}-{variant}"] == index, "the release tag names the same bytes"
        assert json.loads((tag.cwd / "release" / "release-tags.json").read_text())["variants"][variant]["digest"] == index
        if variant == "als-hub-dev":   # moves only in the release-hub-channel job, never on a push to main or in release-tag
            assert f"{IMAGE_REPOSITORY}:{variant}" not in tags
        else:
            assert tags[f"{IMAGE_REPOSITORY}:{variant}"] == index, f"channel :{variant} moved to this run's index"
        assert record["variants"][variant]["digest"] == index
    assert json.loads((prod.cwd / "promotion" / "promotion.json").read_text())["new"]["digest"] == \
        tags[f"{IMAGE_REPOSITORY}:sha-{commit}-als-prod"]
    calls = state["calls"]
    first_push = next(i for i, c in enumerate(calls) if c[:1] == ["push"])
    assert any(c[:1] == ["login"] for c in calls[:first_push]), "the login step precedes the first push"
    tag_calls = calls[len(after_prod):]
    assert not any(c[:1] in (["push"], ["tag"], ["load"]) for c in tag_calls), "the tag path pushes and builds nothing"
    assert len([c for c in tag_calls if c[:3] == ["buildx", "imagetools", "create"]]) == len(rm.VARIANTS), "one re-tag per variant"
    assert "dry-run-token-never-stored" not in json.dumps(state)
    assert (tmp_path / "summary.md").read_text().count("### Published") == 1


@needs_git
def test_an_archive_whose_bytes_are_not_the_tested_ones_is_refused_with_diagnostics(tmp_path: Path) -> None:
    """The amd64 archive carries an als-dev image with one more layer than the manifest records: the after-load verify
    refuses before any login, and the failure step leaves the daemon's view for the diagnostics artifact."""
    commit = _head()
    _stage(tmp_path / "artifacts", commit, tamper="als-dev")
    env = _env(tmp_path, commit, "config")
    publish = Job(tmp_path, "publish", env)
    publish.step("O06 still approved")
    publish.step("Download this run's manifests")
    proc = publish.step("Verify each manifest", expect=1)
    assert "als-dev: rootfs layers differ from the tested image" in proc.stderr
    publish.step("Diagnostics on a refusal")
    assert (publish.cwd / "candidate" / "docker-info.txt").exists()
    assert (publish.cwd / "candidate" / "amd64" / "loaded.json").exists()
    state = json.loads((tmp_path / "state.json").read_text())
    assert not state["tags"] and not any(c[:1] == ["login"] for c in state["calls"])
