"""Behaviour of the T24D CI scripts with a fake docker/registry (no Docker, no network).

* scripts/ci/image_checks.py   - post-build checks per variant
* scripts/ci/release_manifest.py - release manifest build and verification
* scripts/ci/publish_candidate.py - immutable-tag publication of the tested bytes
* scripts/ci/promote_channel.py  - channel re-tag rules (forward, rollback; any published digest
  may reach :als-prod, owner decision O-O6 D2.3)
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import pytest

REPO = Path(__file__).resolve().parents[2]
CI = REPO / "scripts" / "ci"
COMMIT = "a" * 40
OLDER = "b" * 40
NEWER = "c" * 40
REPO_IMG = "ghcr.io/fair2wise/fair2wise"


def _load(name: str):
    if str(CI) not in sys.path:
        sys.path.insert(0, str(CI))
    spec = importlib.util.spec_from_file_location(name, CI / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


ic = _load("image_checks")
_spec = importlib.util.spec_from_file_location("f2w_supervisor_for_tests", REPO / "docker" / "entrypoint" / "f2w_supervisor.py")
sup = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = sup  # dataclasses resolve their module by name
_spec.loader.exec_module(sup)
rm = _load("release_manifest")
pc = _load("publish_candidate")
pr = _load("promote_channel")
rt = _load("release_tag")


def done(code: int = 0, out: str = "", err: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess([], code, out, err)


def digest(ch: str) -> str:
    return "sha256:" + ch * 64


# ------------------------------------------------------------------ image_checks ---------
class FakeImage:
    """Answers the docker calls image_checks makes, as a correct image would."""

    def __init__(self, variant: str, **overrides: Any) -> None:
        self.variant = variant
        self.o = overrides
        self.calls: List[List[str]] = []

    def inspect(self) -> Dict[str, Any]:
        labels = {"f2w.profile": self.variant, "f2w.base_path": "/fair2wise",
                  "f2w.tiled_mode": ic.TILED_MODE[self.variant],
                  "org.opencontainers.image.revision": COMMIT}
        labels.update(self.o.get("labels", {}))
        env = ["PATH=/usr/bin", "F2W_DOTENV=off"] + self.o.get("env", [])
        return {"Id": digest("1"), "Os": "linux", "Architecture": "amd64", "Size": 1,
                "RootFS": {"Layers": [digest("2"), digest("3")]},
                "Config": {"User": self.o.get("user", "10001:10001"), "Labels": labels, "Env": env,
                           "ExposedPorts": {"8080/tcp": {}}}}

    def __call__(self, args: Sequence[str], timeout: float) -> subprocess.CompletedProcess:
        args = list(args)
        self.calls.append(args)
        if args[:2] == ["image", "inspect"]:
            return done(out=json.dumps([self.inspect()]))
        if args[0] == "rm":
            return done()
        assert args[0] == "run"
        rest = args[args.index(f"img:{self.variant}") + 1:]
        entry = args[args.index("--entrypoint") + 1] if "--entrypoint" in args else None
        if entry == "id":
            return done(out=self.o.get("id", "uid=10001(fair2wise) gid=10001(fair2wise)\n"))
        if entry == "sh" and "find" in rest[-1]:
            return done(1, out=self.o.get("find", ""))
        if entry == "sh":
            return done(self.o.get("opt_tiled", 0 if self.variant != "local" else 1))
        if entry == "python" and rest[:1] == [ic.PREFLIGHT[0]]:
            return self.preflight(args)
        if entry and entry.endswith("python"):
            return done(out="0.2.21\n")
        if rest == ["--check"]:
            return done(out=json.dumps(self.plan(args)))
        # A refusal: the profile refuses everything the checks try.
        code = self.o.get("refusal_code", 78)
        text = "preflight: F2W_CORS_ORIGINS is required" if "--tmpfs" in args else "refused: not a mount point"
        if self.variant == "als-hub-dev":  # the real messages of validate_external_url
            text += "; must not target an ALS Tiled host; targets a non-public Tiled only"
        return done(code, err=text)

    def plan(self, args: List[str]) -> Dict[str, Any]:
        """The supervisor's real ``--check`` resolution of the variant's own profile file (docker/profiles), with the
        image's port and the ``-e`` values the check passes, so a profile/check mismatch fails here, not on a runner."""
        deployed = dict(args[i + 1].split("=", 1) for i, a in enumerate(args) if a == "-e")
        profile = sup.load_profile(REPO / "docker" / "profiles" / f"{self.variant}.json")
        env, _ = sup.resolve_environment({"F2W_GATEWAY_PORT": "8080", **deployed}, profile)
        units = sup.Supervisor(profile, env).units
        services = [{"name": u.service.name, "health": u.health_url or f"alive_for={u.service.health.alive_for}"}
                    for u in units]
        services += [{"name": "tiled"}] if self.o.get("als_tiled") else []
        if "gateway_service" in self.o:
            services = [x for x in services if x["name"] != "gateway"] + ([{"name": "gateway"}] if self.o["gateway_service"] else [])
        shown = sorted(set(profile.locked_env) | set(profile.env) | {sup.DOTENV_VAR})
        return {"profile": profile.profile, "tiled_mode": profile.tiled_mode,
                "env": {k: env[k] for k in shown if k in env}, "services": services}

    def preflight(self, args: List[str]) -> subprocess.CompletedProcess:
        """The image preflight run directly: passes only with every mount and, on ALS, CORS."""
        mounted = {a.split(":", 1)[0] for i, a in enumerate(args) if i and args[i - 1] == "--tmpfs"}
        cors = any(a.startswith("F2W_CORS_ORIGINS=") for a in args)
        problems = [f"{m} is not a mount point" for m in ic.MOUNTS[self.variant] if m not in mounted]
        if self.variant in ic.CENTRAL and not cors:
            problems.append("F2W_CORS_ORIGINS is required")
        facts = {"profile": self.variant, "gateway_port": self.o.get("gateway_port", 8080),
                 "cors_origins": int(cors)}
        result = {"ok": not problems, "problems": problems, "facts": facts}
        if problems:
            return done(78, err=json.dumps(result))
        return done(out=json.dumps(result))


@pytest.mark.parametrize("variant", ic.VARIANTS)
def test_image_checks_pass_for_a_correct_image(variant: str) -> None:
    fake = FakeImage(variant)
    report = ic.Checker(variant, f"img:{variant}", commit=COMMIT, tiled_version="0.2.21", runner=fake).run_all()
    assert report.passed, [r for r in report.results if not r.ok]
    names = {r.name for r in report.results}
    assert {"--check plan", "no private files (find)", "uid 10001", "user is 10001"} <= names
    assert any(n.startswith("exit 78: F2W_DEPLOYMENT_PROFILE") for n in names)
    if variant == "local":
        assert "tiled 0.2.21 present" in names
    elif variant == "als-hub-dev":
        assert {"no tiled server (/opt/tiled absent)", "exit 78: central ALS F2W_TILED_URL",
                "exit 78: public F2W_TILED_URL", "exit 78: managed-only F2W_TILED_PORT"} <= names
    else:
        assert {"no tiled server (/opt/tiled absent)", "exit 78: F2W_CORS_ORIGINS required",
                "exit 78: state not mounted, no F2W_CORS_ORIGINS", "exit 78: other central F2W_TILED_URL"} <= names
    assert "exit 78: state not mounted" in names
    assert "preflight passes as deployed" in names
    runs = [c for c in fake.calls if c[0] == "run"]
    assert runs and all(c[c.index("--network") + 1] == "none" for c in runs)
    # The ALS plan and preflight are resolved as deployed: with a browser origin.
    check = next(c for c in runs if c[-1] == "--check")
    assert ("-e", f"F2W_CORS_ORIGINS={ic.CI_ORIGIN}") in zip(check, check[1:]) or variant in ("local", "als-hub-dev")
    if variant == "als-hub-dev":
        assert ("-e", f"F2W_TILED_URL={ic.HUB_TILED_URL}") in zip(check, check[1:])
    for call in runs:
        passed = [call[i + 1].split("=", 1)[0] for i, a in enumerate(call) if a == "-e"]
        assert not [n for n in passed if ic.SECRET_NAME.search(n)], passed
    assert report.identity["image_id"] == digest("1")


def test_als_hub_dev_runs_without_the_gateway_and_the_central_variants_with_it() -> None:
    """als-hub-dev defaults to F2W_GATEWAY=off (the API serves 8080 itself); a plan with a gateway fails it, and a
    central plan without one fails too."""
    hub = FakeImage("als-hub-dev")
    assert "gateway" not in [s["name"] for s in hub.plan(["run", "img:als-hub-dev", "--check"])["services"]]
    for variant, override in (("als-hub-dev", {"gateway_service": True}), ("als-dev", {"gateway_service": False})):
        fake = FakeImage(variant, **override)
        report = ic.Checker(variant, f"img:{variant}", commit=COMMIT, tiled_version="0.2.21", runner=fake).run_all()
        assert "--check plan" in {r.name for r in report.results if not r.ok}, variant


@pytest.mark.parametrize("override,failed", [
    ({"find": "/app/papers/x.pdf\n"}, "no private files (find)"),
    ({"id": "uid=0(root)\n"}, "uid 10001"),
    ({"user": "root"}, "user is 10001"),
    ({"refusal_code": 0}, "exit 78: F2W_DEPLOYMENT_PROFILE=local"),
    ({"refusal_code": 124}, "exit 78: F2W_DEPLOYMENT_PROFILE=local"),
    ({"opt_tiled": 1}, "no tiled server (/opt/tiled absent)"),
    ({"als_tiled": True}, "--check plan"),
    ({"labels": {"f2w.profile": "als-prod"}}, "label f2w.profile"),
    ({"labels": {"org.opencontainers.image.revision": OLDER}}, "label revision is the build commit"),
    ({"env": ["CBORG_API_KEY=x"]}, "no credential names in the image environment"),
    ({"gateway_port": 8090}, "preflight passes as deployed"),
])
def test_image_checks_fail_on_a_bad_image(override: Dict[str, Any], failed: str) -> None:
    fake = FakeImage("als-dev", **override)
    report = ic.Checker("als-dev", "img:als-dev", commit=COMMIT, tiled_version="0.2.21", runner=fake).run_all()
    assert not report.passed
    assert failed in {r.name for r in report.results if not r.ok}
    if override.get("refusal_code") == 124:
        assert any(c[0] == "rm" for c in fake.calls), "a container that did not refuse is removed"


# ------------------------------------------------------------------ release_manifest -----
def _checks(tmp: Path, *, fail: Optional[str] = None) -> List[Path]:
    paths = []
    for variant in rm.VARIANTS:
        report = {"variant": variant, "passed": variant != fail,
                  "identity": {"image_id": digest(str(rm.VARIANTS.index(variant) + 1)),
                               "rootfs_layers": [digest("e"), digest(str(rm.VARIANTS.index(variant) + 5))],
                               "platform": "linux/amd64", "size": 1,
                               "labels": {"f2w.profile": variant, "org.opencontainers.image.revision": COMMIT}},
                  "checks": [{"name": "uid 10001", "ok": variant != fail, "detail": ""}]}
        path = tmp / f"checks-{variant}.json"
        path.write_text(json.dumps(report), encoding="utf-8")
        paths.append(path)
    return paths


def _in_git_work_tree() -> bool:
    probe = subprocess.run(["git", "-C", str(REPO), "rev-parse", "--is-inside-work-tree"],
                           capture_output=True, text=True)
    return probe.returncode == 0 and probe.stdout.strip() == "true"


# build_manifest reads `git rev-parse <commit>:ui` from the checkout, as it does in CI. A
# `git archive` export has no .git, so these cases cannot run there (same rule as 5177075).
needs_git = pytest.mark.skipif(not _in_git_work_tree(), reason="release manifest needs a git checkout")


def _manifest(tmp: Path, **kw: Any) -> Dict[str, Any]:
    head = subprocess.run(["git", "-C", str(REPO), "rev-parse", "HEAD"], capture_output=True, text=True,
                          check=True).stdout.strip()
    checks = rm.load_checks(_checks(tmp, fail=kw.pop("fail", None)))
    for entry in checks.values():
        entry["identity"]["labels"]["org.opencontainers.image.revision"] = head
    manifest = rm.build_manifest(root=REPO, commit=head, ref="refs/heads/main", event=kw.pop("event", "push"),
                                 repository="fair2wise/fair2wise", image_repository=REPO_IMG, run_id="42",
                                 run_attempt="1", server_url="https://github.com", checks=checks,
                                 base_images={"python:3.12-slim": "python@" + digest("9")}, **kw)
    return manifest


@needs_git
def test_manifest_records_commit_digests_locks_tiled_and_ui_tree(tmp_path: Path) -> None:
    m = _manifest(tmp_path)
    assert m["schema"] == "f2w.release-manifest/v1"
    assert set(m["variants"]) == set(rm.VARIANTS)
    assert m["variants"]["local"]["bundles_tiled_server"] is True
    assert m["variants"]["als-prod"]["tiled_url"] == "https://tiled.als.lbl.gov"
    assert m["variants"]["als-dev"]["required_runtime_env"] == ["F2W_CORS_ORIGINS"]
    assert m["variants"]["als-hub-dev"]["tiled_mode"] == "external" and m["variants"]["als-hub-dev"]["tiled_url"] is None
    assert m["variants"]["als-hub-dev"]["bundles_tiled_server"] is False
    assert {"pixi.toml", "pixi.lock", "ui/package-lock.json"} <= set(m["locks"])
    assert m["tiled"]["wheel_sha256"] == "de34646b0d3463cad4849decdec71bb86b3fbb4679be6bd26da9d4665bdc21b5"
    assert m["tiled"]["lock_records_pinned_hash"] is True
    assert m["frozen_ui_tree"]["pinned"] == rm.frozen_ui_pin(REPO)
    assert m["frozen_ui_tree"]["matches"] is (m["frozen_ui_tree"]["actual"] == m["frozen_ui_tree"]["pinned"])
    assert m["platforms_tested"] == ["linux/amd64"]
    # D2.9: the base images stay tag-referenced; the resolved digests are recorded.
    assert m["base_images"] == {"python:3.12-slim": "python@" + digest("9")}
    assert m["base_image_digests"] == {"python:3.12-slim": digest("9")}
    assert m["binary_report"] is None  # none asked for in this build
    if m["frozen_ui_tree"]["matches"]:
        assert m["candidate_ok"] and not m["problems"]
        rm.verify_manifest(m, commit=m["commit"])


@needs_git
def test_manifest_refuses_an_unresolved_base_image(tmp_path: Path) -> None:
    """D2.9: a base image CI could not resolve to a digest is a refusal, not a silent gap."""
    head = subprocess.run(["git", "-C", str(REPO), "rev-parse", "HEAD"], capture_output=True, text=True,
                          check=True).stdout.strip()
    checks = rm.load_checks(_checks(tmp_path))
    for entry in checks.values():
        entry["identity"]["labels"]["org.opencontainers.image.revision"] = head
    m = rm.build_manifest(root=REPO, commit=head, ref="refs/heads/main", event="push",
                          repository="fair2wise/fair2wise", image_repository=REPO_IMG, run_id="42",
                          run_attempt="1", server_url="https://github.com", checks=checks,
                          base_images={"python:3.12-slim": "python:3.12-slim", "node:20-bookworm-slim": "node@" + digest("8")})
    assert m["base_image_digests"] == {"node:20-bookworm-slim": digest("8"), "python:3.12-slim": None}
    assert m["candidate_ok"] is False
    assert any("python:3.12-slim was not resolved to a digest" in p for p in rm.refusals(m["problems"]))


@needs_git
def test_manifest_references_the_newest_binary_report_without_gating(tmp_path: Path) -> None:
    """D2.10: the newest committed report is referenced in the manifest; its verdict never decides."""
    latest = rm.latest_binary_report(REPO)
    assert latest and latest.startswith("docs/migration/reviews/") and latest.endswith(".json")
    assert "binary_report" in Path(latest).name
    head = subprocess.run(["git", "-C", str(REPO), "rev-parse", "HEAD"], capture_output=True, text=True,
                          check=True).stdout.strip()
    checks = rm.load_checks(_checks(tmp_path))
    for entry in checks.values():
        entry["identity"]["labels"]["org.opencontainers.image.revision"] = head
    m = rm.build_manifest(root=REPO, commit=head, ref="refs/heads/main", event="push",
                          repository="fair2wise/fair2wise", image_repository=REPO_IMG, run_id="42",
                          run_attempt="1", server_url="https://github.com", checks=checks,
                          base_images={}, binary_report=latest)
    assert m["binary_report"]["path"] == latest and m["binary_report"]["gating"] is False
    assert len(m["binary_report"]["sha256"]) == 64
    assert not any("binary" in p.lower() for p in m["problems"]), "a NOT_PASS verdict is recorded, never a problem"
    # The publication record carries the manifest's reference unless another is given.
    m.update(candidate_ok=True, problems=[])
    m["frozen_ui_tree"]["matches"] = True
    record = rm.build_publication(m, digests={v: digest("4") for v in rm.VARIANTS}, tags={}, run_url="u", actor="a")
    assert record["binary_report"] == m["binary_report"]


@needs_git
def test_manifest_with_a_failed_variant_is_never_publishable(tmp_path: Path) -> None:
    m = _manifest(tmp_path, fail="als-prod")
    assert not m["candidate_ok"]
    with pytest.raises(rm.ManifestError):
        rm.verify_manifest(m, commit=m["commit"])


@needs_git
@pytest.mark.parametrize("mutate", [
    lambda m: m.update(event="pull_request"),
    lambda m: m.update(commit=OLDER),
    lambda m: m["variants"].pop("als-dev"),
    lambda m: m["variants"]["local"].update(image_id="latest"),
    lambda m: m["frozen_ui_tree"].update(matches=False),
])
def test_verify_manifest_refuses(tmp_path: Path, mutate) -> None:
    m = _manifest(tmp_path)
    m.update(candidate_ok=True, problems=[])
    m["frozen_ui_tree"]["matches"] = True
    commit = m["commit"]
    mutate(m)
    with pytest.raises(rm.ManifestError):
        rm.verify_manifest(m, commit=commit)


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True,
                          env={"PATH": "/usr/bin:/bin", "HOME": str(repo), "GIT_CONFIG_NOSYSTEM": "1",
                               "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x", "GIT_COMMITTER_NAME": "t",
                               "GIT_COMMITTER_EMAIL": "t@x"}).stdout.strip()


def test_shipped_untracked_files_are_the_copied_files_missing_from_the_commit(tmp_path: Path) -> None:
    """A5-1: files under the Dockerfile's context COPY sources that the commit does not hold,
    minus what .dockerignore drops; files outside the COPY sources never count."""
    repo = tmp_path / "repo"
    (repo / "storage" / "kg").mkdir(parents=True)
    (repo / "app").mkdir()
    (repo / "docs").mkdir()
    (repo / "Dockerfile").write_text(
        "FROM python:3.12-slim AS other\nRUN true\n"
        "FROM python:3.12-slim AS runtime-base\n"
        "COPY app/ ./app/\n"
        "COPY storage/kg/ \\\n    ./storage/kg/\n"
        "COPY --from=other /x /y\n"
        "FROM runtime-base AS local\nCOPY docker/profiles/local.json /etc/p.json\n"
        "FROM runtime-base AS als-dev\nFROM runtime-base AS als-prod\n", encoding="utf-8")
    (repo / ".dockerignore").write_text("**/__pycache__\n**/*.sqlite\n", encoding="utf-8")
    (repo / "app" / "a.py").write_text("x = 1\n")
    (repo / "storage" / "kg" / "tracked.json").write_text("{}")
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    head = _git(repo, "rev-parse", "HEAD")
    assert rm.shipped_untracked_files(repo, head) == []
    (repo / "storage" / "kg" / "harvest.json").write_text("{}")  # untracked, shipped
    (repo / "storage" / "kg" / "cache.sqlite").write_text("")  # untracked, dockerignored
    (repo / "app" / "__pycache__").mkdir()
    (repo / "app" / "__pycache__" / "a.pyc").write_bytes(b"\x00")  # dockerignored
    (repo / "app" / "b.py").write_text("y = 2\n")  # untracked, shipped
    (repo / "docs" / "note.md").write_text("outside the COPY sources")
    (repo / "docker" / "profiles").mkdir(parents=True)
    (repo / "docker" / "profiles" / "local.json").write_text("{}")  # untracked single-file COPY
    assert rm.shipped_untracked_files(repo, head) == ["app/b.py", "docker/profiles/local.json",
                                                      "storage/kg/harvest.json"]
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "track them")
    assert rm.shipped_untracked_files(repo, _git(repo, "rev-parse", "HEAD")) == []
    assert rm.shipped_untracked_files(repo, head)  # the older commit still lacks them


def test_context_copy_sources_follow_the_final_lineages_of_the_real_dockerfile() -> None:
    sources = rm.context_copy_sources((REPO / "Dockerfile").read_text(encoding="utf-8"))
    assert {"app", "scripts", "storage/kg", "storage/terminology", "storage/schema",
            "docker/entrypoint", "docker/profiles/local.json", "docker/profiles/als-prod.json"} <= set(sources)
    assert not any(s.startswith("/build/") for s in sources)  # --from copies are not context copies
    assert "ui" not in sources and "splash_links" not in sources  # built in other stages / agent only


@needs_git
def test_shipped_untracked_files_warn_until_pc1_then_refuse(tmp_path: Path, monkeypatch) -> None:
    """Pre-PC-1 behaviour (``refuse_shipped_untracked=False``): recorded in the manifest and as a
    WARNING in problems, the candidate still passes. Since PC-1 (2026-10-30) the module default
    ``REFUSE_SHIPPED_UNTRACKED_FILES`` is True and the same condition refuses the candidate."""
    planted = ["storage/terminology/extracted_terms_private.json", "storage/terminology/other.json"]
    monkeypatch.setattr(rm, "shipped_untracked_files", lambda root, commit: planted)
    m = _manifest(tmp_path, refuse_shipped_untracked=False)  # the pre-PC-1 warning behaviour
    assert m["shipped_untracked_files"] == planted
    warnings = [p for p in m["problems"] if p.startswith(rm.WARNING_PREFIX)]
    assert len(warnings) == 1 and "2 file(s)" in warnings[0] and planted[0] in warnings[0]
    assert rm.refusals(m["problems"]) == [p for p in m["problems"] if not p.startswith(rm.WARNING_PREFIX)]
    if m["frozen_ui_tree"]["matches"]:
        assert m["candidate_ok"] is True
        rm.verify_manifest(m, commit=m["commit"])  # a warning alone never refuses
    head = m["commit"]
    checks = rm.load_checks(_checks(tmp_path))
    for entry in checks.values():
        entry["identity"]["labels"]["org.opencontainers.image.revision"] = head
    strict = rm.build_manifest(root=REPO, commit=head, ref="refs/heads/main", event="push",
                               repository="fair2wise/fair2wise", image_repository=REPO_IMG, run_id="42",
                               run_attempt="1", server_url="https://github.com", checks=checks,
                               base_images={}, refuse_shipped_untracked=True)
    assert strict["candidate_ok"] is False
    assert any("not tracked" in p and not p.startswith(rm.WARNING_PREFIX) for p in strict["problems"])
    with pytest.raises(rm.ManifestError, match="did not pass"):
        rm.verify_manifest(strict, commit=head)
    assert rm.REFUSE_SHIPPED_UNTRACKED_FILES is True  # PC-1 decided 2026-10-30 (O-D3): refusal by default
    default = _manifest(tmp_path)  # the module default now refuses
    assert default["candidate_ok"] is False and not any(p.startswith(rm.WARNING_PREFIX) for p in default["problems"])


def test_manifest_without_untracked_files_records_an_empty_list(tmp_path: Path, monkeypatch) -> None:
    if not _in_git_work_tree():
        pytest.skip("release manifest needs a git checkout")
    monkeypatch.setattr(rm, "shipped_untracked_files", lambda root, commit: [])
    m = _manifest(tmp_path)
    assert m["shipped_untracked_files"] == []
    assert not any(p.startswith(rm.WARNING_PREFIX) for p in m["problems"])


def _loaded(m: Dict[str, Any]) -> List[Dict[str, Any]]:
    return [{"Id": e["image_id"], "RootFS": {"Layers": list(e["rootfs_layers"])}, "RepoTags": [f"f2w-candidate:{v}"],
             "Config": {"Labels": dict(e["labels"])}} for v, e in m["variants"].items()]


@needs_git
def test_verify_images_needs_the_tested_layers_labels_and_tags(tmp_path: Path) -> None:
    m = _manifest(tmp_path)
    refs = {v: f"f2w-candidate:{v}" for v in rm.VARIANTS}
    rm.verify_images(m, _loaded(m), refs, commit=m["commit"])
    loaded = _loaded(m)
    loaded[1]["RootFS"]["Layers"] = [digest("f")]
    with pytest.raises(rm.ManifestError, match="rootfs layers"):
        rm.verify_images(m, loaded, refs)
    loaded = _loaded(m)
    loaded[0]["Config"]["Labels"]["f2w.profile"] = "als-prod"
    with pytest.raises(rm.ManifestError, match="profile label"):
        rm.verify_images(m, loaded, refs)
    loaded = _loaded(m)
    loaded[2]["Config"]["Labels"]["org.opencontainers.image.revision"] = "0" * 40
    with pytest.raises(rm.ManifestError, match="revision label"):
        rm.verify_images(m, loaded, refs, commit=m["commit"])
    loaded = _loaded(m)
    loaded[2]["Config"]["Labels"]["f2w.tiled_mode"] = "managed"      # any other recorded label differs
    with pytest.raises(rm.ManifestError, match="labels differ"):
        rm.verify_images(m, loaded, refs)
    loaded = _loaded(m)
    loaded[0]["RepoTags"] = ["f2w-candidate:something-else"]
    with pytest.raises(rm.ManifestError, match="expected exactly one"):
        rm.verify_images(m, loaded, refs)
    with pytest.raises(rm.ManifestError, match="no local tag"):
        rm.verify_images(m, _loaded(m), {"local": "f2w-candidate:local"})


@needs_git
def test_verify_images_accepts_another_image_id_for_the_same_bytes_and_says_so(tmp_path: Path, capsys: Any) -> None:
    """v0.1.1: the amd64 runner's daemon reported the loaded arm64 als-dev image under an id other than the one the arm64
    build runner recorded, with identical layers and labels. The id is reported, the bytes decide."""
    m = _manifest(tmp_path)
    refs = {v: f"f2w-candidate:{v}" for v in rm.VARIANTS}
    loaded = _loaded(m)
    loaded[1]["Id"] = digest("c")
    rm.verify_images(m, loaded, refs, commit=m["commit"])
    err = capsys.readouterr().err
    assert "warning" in err and digest("c") in err and m["variants"]["als-dev"]["image_id"] in err
    loaded[1]["RootFS"]["Layers"] = loaded[1]["RootFS"]["Layers"][:-1]
    with pytest.raises(rm.ManifestError, match="rootfs layers"):
        rm.verify_images(m, loaded, refs)


def test_binary_report_is_recorded_but_never_gates(tmp_path: Path) -> None:
    ref = rm.binary_reference(REPO, "docs/migration/reviews/H3/evidence/binary_report_pre_h3.json")
    assert ref["gating"] is False and len(ref["sha256"]) == 64
    with pytest.raises(rm.ManifestError):
        rm.binary_reference(REPO, "../outside.json")


# ------------------------------------------------------------------ registry fakes -------
class FakeRegistry:
    """Tags -> digest, digest -> config, and a linear commit history OLDER < COMMIT < NEWER."""

    HISTORY = [OLDER, COMMIT, NEWER]

    def __init__(self) -> None:
        self.tags: Dict[str, str] = {}
        self.configs: Dict[str, Dict[str, Any]] = {}
        self.media: Dict[str, str] = {}
        self.calls: List[List[str]] = []
        self.local: Dict[str, Dict[str, Any]] = {}
        self.retag_to: Optional[str] = None
        self.platform_of: Dict[str, str] = {}
        self.index: Dict[str, Dict[str, str]] = {}  # index digest -> {platform: image digest}

    def add(self, dg: str, variant: str, revision: str, layers: Optional[List[str]] = None, *tags: str) -> None:
        self.configs[dg] = {"config": {"Labels": {"f2w.profile": variant, "org.opencontainers.image.revision": revision}},
                            "rootfs": {"diff_ids": layers or [digest("e")]}}
        for tag in tags:
            self.tags[f"{REPO_IMG}:{tag}"] = dg

    def resolve(self, ref: str) -> Optional[str]:
        if "@" in ref:
            dg = ref.split("@", 1)[1]
            return dg if dg in self.configs else None
        return self.tags.get(ref)

    def __call__(self, cmd: Sequence[str]) -> subprocess.CompletedProcess:
        cmd = list(cmd)
        self.calls.append(cmd)
        if cmd[:4] == ["docker", "buildx", "imagetools", "inspect"]:
            dg = self.resolve(cmd[4])
            if dg is None:
                return done(1, err="not found")
            if cmd[6] == "{{json .Manifest}}":
                desc: Dict[str, Any] = {"digest": dg, "mediaType": self.media.get(
                    dg, "application/vnd.oci.image.manifest.v1+json")}
                if dg in self.index:
                    desc["mediaType"] = "application/vnd.oci.image.index.v1+json"
                    desc["manifests"] = [{"digest": d, "platform": {"os": plat.split("/")[0],
                                                                    "architecture": plat.split("/")[1]}}
                                         for plat, d in self.index[dg].items()]
                    desc["manifests"].append({"digest": digest("d"), "platform": {"os": "unknown",
                                                                                  "architecture": "unknown"}})
                return done(out=json.dumps(desc))
            return done(out=json.dumps(self.configs[dg]))
        if cmd[:4] == ["docker", "buildx", "imagetools", "create"]:
            sources = [self.resolve(s) for s in cmd[6:]]
            if len(sources) > 1:  # a new multi-arch index over the given platform images
                kids = {self.platform_of[s]: s for s in sources}
                idx = "sha256:" + format(abs(hash(tuple(sorted(kids.items())))) % 16 ** 8, "08x") * 8
                self.index[idx] = kids
                labels = self.configs[sources[0]]
                self.configs[idx] = labels
                self.tags[cmd[5]] = idx
                return done()
            self.tags[cmd[5]] = self.retag_to or sources[0]
            return done()
        if cmd[:2] == ["docker", "tag"]:
            self.local[cmd[3]] = self.local[cmd[2]]
            return done()
        if cmd[:2] == ["docker", "push"]:
            image = self.local[cmd[2]]
            self.add(image["digest"], image["variant"], image["revision"], image["layers"])
            if image.get("platform"):
                self.platform_of[image["digest"]] = image["platform"]
            self.tags[cmd[2]] = image["digest"]
            return done()
        if cmd[:2] == ["git", "-C"] and cmd[3:5] == ["merge-base", "--is-ancestor"]:
            older, newer = cmd[5], cmd[6]
            return done(0 if self.HISTORY.index(older) <= self.HISTORY.index(newer) else 1)
        raise AssertionError(cmd)


def promote(reg: FakeRegistry, variant: str, dg: str, rollback: bool = False, reason: str = "") -> Dict[str, Any]:
    return pr.promote(pr.Registry(REPO_IMG, runner=reg), variant=variant, digest=dg, rollback=rollback,
                      reason=reason, actor="owner", run_url="https://example.invalid/run")


# ------------------------------------------------------------------ promote_channel ------
def test_first_and_forward_promotion_retags_the_published_digest() -> None:
    reg = FakeRegistry()
    reg.add(digest("1"), "als-dev", OLDER, None, f"sha-{OLDER}-als-dev")
    reg.add(digest("2"), "als-dev", COMMIT, None, f"sha-{COMMIT}-als-dev")
    first = promote(reg, "als-dev", digest("1"))
    assert first["previous"]["digest"] is None and reg.tags[f"{REPO_IMG}:als-dev"] == digest("1")
    second = promote(reg, "als-dev", digest("2"))
    assert second["previous"] == {"digest": digest("1"), "revision": OLDER}
    assert reg.tags[f"{REPO_IMG}:als-dev"] == digest("2")
    assert not [c for c in reg.calls if c[:2] in (["docker", "push"], ["docker", "build"])]


def test_stale_build_cannot_move_a_channel_backwards_but_rollback_can() -> None:
    reg = FakeRegistry()
    reg.add(digest("1"), "local", OLDER, None, f"sha-{OLDER}-local")
    reg.add(digest("2"), "local", COMMIT, None, f"sha-{COMMIT}-local", "local")
    with pytest.raises(pr.PromotionRefused, match="backwards"):
        promote(reg, "local", digest("1"))
    with pytest.raises(pr.PromotionRefused, match="reason"):
        promote(reg, "local", digest("1"), rollback=True)
    record = promote(reg, "local", digest("1"), rollback=True, reason="bad release")
    assert record["rollback"] and reg.tags[f"{REPO_IMG}:local"] == digest("1")
    reg.add(digest("3"), "local", NEWER, None, f"sha-{NEWER}-local")
    with pytest.raises(pr.PromotionRefused, match="not older"):
        promote(reg, "local", digest("3"), rollback=True, reason="wrong way")


def test_any_published_als_prod_digest_can_be_promoted_regardless_of_als_dev() -> None:
    """D2.3: any tested digest may reach :als-prod; :als-dev carrying another commit is no bar."""
    reg = FakeRegistry()
    reg.add(digest("1"), "als-dev", OLDER, None, f"sha-{OLDER}-als-dev", "als-dev")
    reg.add(digest("2"), "als-prod", COMMIT, None, f"sha-{COMMIT}-als-prod")
    record = promote(reg, "als-prod", digest("2"))
    assert record["changed"] and reg.tags[f"{REPO_IMG}:als-prod"] == digest("2")
    assert reg.tags[f"{REPO_IMG}:als-dev"] == digest("1"), "moving prod never touches dev"
    # The other rules still hold for prod: only a published digest of the als-prod variant.
    reg.add(digest("3"), "als-prod", NEWER, None)
    with pytest.raises(pr.PromotionRefused, match="only digests written by the publish job"):
        promote(reg, "als-prod", digest("3"))


@pytest.mark.parametrize("case", ["unknown", "wrong-profile", "not-published", "index", "retag-drift", "bad-digest"])
def test_promotion_refusals(case: str) -> None:
    reg = FakeRegistry()
    reg.add(digest("1"), "als-dev", COMMIT, None, f"sha-{COMMIT}-als-dev")
    target = digest("1")
    if case == "unknown":
        target = digest("7")
    elif case == "wrong-profile":
        reg.configs[digest("1")]["config"]["Labels"]["f2w.profile"] = "local"
    elif case == "not-published":
        reg.tags[f"{REPO_IMG}:sha-{COMMIT}-als-dev"] = digest("8")
    elif case == "index":
        reg.media[digest("1")] = "application/vnd.oci.image.index.v1+json"
    elif case == "retag-drift":
        reg.retag_to = digest("9")
    elif case == "bad-digest":
        target = "latest"
    with pytest.raises(pr.PromotionRefused):
        promote(reg, "als-dev", target)
    if case != "retag-drift":
        assert f"{REPO_IMG}:als-dev" not in reg.tags


# ------------------------------------------------------------------ publish_candidate ----
def _entry(n: str) -> Dict[str, Any]:
    return {"image_id": digest(n), "rootfs_layers": [digest("e"), digest(n)]}


def test_publish_pushes_immutable_and_release_tags_never_channels() -> None:
    reg = FakeRegistry()
    pub = pc.Publisher(REPO_IMG, runner=reg)
    reg.local["f2w-candidate:als-dev"] = {"digest": digest("4"), "variant": "als-dev", "revision": COMMIT,
                                          "layers": _entry("2")["rootfs_layers"]}
    out = pub.publish_variant("als-dev", _entry("2"), commit=COMMIT, local_ref="f2w-candidate:als-dev",
                              semver="v1.2.3")
    assert out == {"digest": digest("4"),
                   "tags": [f"{REPO_IMG}:sha-{COMMIT}-als-dev", f"{REPO_IMG}:v1.2.3-als-dev"]}
    assert f"{REPO_IMG}:als-dev" not in reg.tags
    # A re-run with the same bytes is idempotent and pushes nothing.
    pushes = len([c for c in reg.calls if c[:2] == ["docker", "push"]])
    pub.publish_variant("als-dev", _entry("2"), commit=COMMIT, local_ref="f2w-candidate:als-dev", semver="v1.2.3")
    assert len([c for c in reg.calls if c[:2] == ["docker", "push"]]) == pushes


def test_publish_refuses_to_overwrite_an_immutable_tag_or_push_other_bytes() -> None:
    reg = FakeRegistry()
    reg.add(digest("5"), "local", COMMIT, [digest("f")], f"sha-{COMMIT}-local")
    pub = pc.Publisher(REPO_IMG, runner=reg)
    with pytest.raises(pc.PublishRefused, match="never overwritten"):
        pub.publish_variant("local", _entry("1"), commit=COMMIT, local_ref="f2w-candidate:local", semver="")
    reg2 = FakeRegistry()
    reg2.local["f2w-candidate:local"] = {"digest": digest("6"), "variant": "local", "revision": COMMIT,
                                         "layers": [digest("0")]}
    with pytest.raises(pc.PublishRefused, match="differ from the tested image"):
        pc.Publisher(REPO_IMG, runner=reg2).publish_variant("local", _entry("1"), commit=COMMIT,
                                                            local_ref="f2w-candidate:local", semver="")
    reg3 = FakeRegistry()
    reg3.add(digest("7"), "local", OLDER, None, "v1.2.3-local")
    reg3.local["f2w-candidate:local"] = {"digest": digest("8"), "variant": "local", "revision": COMMIT,
                                         "layers": _entry("1")["rootfs_layers"]}
    with pytest.raises(pc.PublishRefused, match="v1.2.3-local"):
        pc.Publisher(REPO_IMG, runner=reg3).publish_variant("local", _entry("1"), commit=COMMIT,
                                                            local_ref="f2w-candidate:local", semver="v1.2.3")


def test_private_file_find_prunes_only_the_locked_third_party_environment() -> None:
    """Package data in the pixi environment is not project data; ``/app`` and the data paths stay searched."""
    assert "-path /opt/fair2wise/pixi/.pixi -prune -o" in ic.PRIVATE_FIND
    assert ic.PRIVATE_FIND.rstrip().endswith("-print 2>/dev/null")
    for pattern in ('"*.pdf"', '"*source_index*"', '"tiled_catalog*"', '".env"', '"*.sqlite*"', '"/app/papers*"'):
        assert pattern in ic.PRIVATE_FIND
    assert "/app" not in ic.PRIVATE_FIND.split("-prune")[0]


def test_base_image_gpg_key_is_allowed_but_other_credential_names_are_not() -> None:
    fake = FakeImage("local", env=["GPG_KEY=ABC123"])
    report = ic.Checker("local", "img:local", commit=COMMIT, tiled_version="0.2.21", runner=fake).run_all()
    assert next(r for r in report.results if r.name == "no credential names in the image environment").ok
    fake = FakeImage("local", env=["GPG_KEY=ABC123", "MP_API_KEY=x"])
    report = ic.Checker("local", "img:local", commit=COMMIT, tiled_version="0.2.21", runner=fake).run_all()
    bad = next(r for r in report.results if r.name == "no credential names in the image environment")
    assert not bad.ok and "MP_API_KEY" in bad.detail and "GPG_KEY" not in bad.detail


# ------------------------------------------------------------------ multi-arch ------------
def _multiarch_registry(variant: str = "als-dev") -> FakeRegistry:
    reg = FakeRegistry()
    for arch, dg, layer in (("amd64", digest("4"), "2"), ("arm64", digest("5"), "3")):
        reg.local[f"f2w-candidate:{variant}-{arch}"] = {
            "digest": dg, "variant": variant, "revision": COMMIT, "layers": _entry(layer)["rootfs_layers"],
            "platform": f"linux/{arch}"}
    return reg


def _publish_multi(reg: FakeRegistry, variant: str = "als-dev", semver: str = "") -> Dict[str, Any]:
    return pc.Publisher(REPO_IMG, runner=reg).publish_multiarch(
        variant, {"linux/amd64": _entry("2"), "linux/arm64": _entry("3")}, commit=COMMIT, semver=semver,
        local_refs={"linux/amd64": f"f2w-candidate:{variant}-amd64", "linux/arm64": f"f2w-candidate:{variant}-arm64"})


def test_multiarch_publish_pushes_each_platform_then_one_immutable_index() -> None:
    reg = _multiarch_registry()
    out = _publish_multi(reg, semver="v1.2.3")
    assert out["platform_digests"] == {"linux/amd64": digest("4"), "linux/arm64": digest("5")}
    assert reg.tags[f"{REPO_IMG}:sha-{COMMIT}-als-dev-amd64"] == digest("4")
    assert reg.tags[f"{REPO_IMG}:sha-{COMMIT}-als-dev-arm64"] == digest("5")
    index = reg.tags[f"{REPO_IMG}:sha-{COMMIT}-als-dev"]
    assert out["digest"] == index and reg.index[index] == out["platform_digests"]
    assert reg.tags[f"{REPO_IMG}:v1.2.3-als-dev"] == index
    assert f"{REPO_IMG}:als-dev" not in reg.tags, "channels are never written by publication"
    # A re-run is idempotent: same platform digests, same index, nothing new pushed.
    pushes = len([c for c in reg.calls if c[:2] == ["docker", "push"]])
    assert _publish_multi(reg, semver="v1.2.3")["digest"] == index
    assert len([c for c in reg.calls if c[:2] == ["docker", "push"]]) == pushes


def test_multiarch_publish_refuses_an_existing_index_over_other_images() -> None:
    reg = _multiarch_registry()
    _publish_multi(reg)
    index = reg.tags[f"{REPO_IMG}:sha-{COMMIT}-als-dev"]
    reg.index[index] = {"linux/amd64": digest("4"), "linux/arm64": digest("6")}
    with pytest.raises(pc.PublishRefused, match="other platform images"):
        _publish_multi(reg)


def test_multiarch_index_can_be_promoted_when_its_platform_images_agree() -> None:
    reg = _multiarch_registry()
    out = _publish_multi(reg)
    record = promote(reg, "als-dev", out["digest"])
    assert record["changed"] and reg.tags[f"{REPO_IMG}:als-dev"] == out["digest"]
    # An index whose platform images disagree on the profile is refused.
    reg2 = _multiarch_registry()
    out2 = _publish_multi(reg2)
    reg2.configs[digest("5")] = {"config": {"Labels": {"f2w.profile": "local",
                                                       "org.opencontainers.image.revision": COMMIT}},
                                 "rootfs": {"diff_ids": [digest("3")]}}
    with pytest.raises(pr.PromotionRefused, match="disagree"):
        promote(reg2, "als-dev", out2["digest"])


def test_publication_record_lists_every_platform_image() -> None:
    manifest = {"commit": COMMIT, "image_repository": REPO_IMG, "workflow_run": {"id": "1"},
                "variants": {v: {"image_id": digest("1")} for v in rm.VARIANTS}, "binary_report": None}
    per = {v: {"linux/amd64": digest("4"), "linux/arm64": digest("5")} for v in rm.VARIANTS}
    record = rm.build_publication(manifest, digests={v: digest("9") for v in rm.VARIANTS}, tags={}, run_url="u",
                                  actor="a", platform_digests=per,
                                  manifests={"linux/amd64": manifest, "linux/arm64": manifest})
    entry = record["variants"]["local"]
    assert entry["digest"] == digest("9") and set(entry["platforms"]) == {"linux/amd64", "linux/arm64"}
    assert entry["platforms"]["linux/arm64"]["reference"] == f"{REPO_IMG}@{digest('5')}"
    assert set(record["manifests"]) == {"linux/amd64", "linux/arm64"}


@needs_git
def test_manifest_records_and_enforces_the_platform(tmp_path: Path) -> None:
    ok = _manifest(tmp_path, platform="linux/amd64")
    assert ok["platform"] == "linux/amd64" and not [p for p in ok["problems"] if "platform" in p]
    wrong = _manifest(tmp_path, platform="linux/arm64")  # the fake checks report linux/amd64 images
    assert any("image platform 'linux/amd64' is not linux/arm64" in p for p in wrong["problems"])
    assert wrong["candidate_ok"] is False
    wrong.update(candidate_ok=True, problems=[])
    wrong["frozen_ui_tree"]["matches"] = True
    with pytest.raises(rm.ManifestError, match="platform"):
        rm.verify_manifest(wrong, commit=wrong["commit"], platform="linux/amd64")


def test_base_images_are_read_from_the_dockerfile_pins_and_must_carry_digests() -> None:
    bi = _load("base_images")
    pins = bi.read_pins((REPO / "Dockerfile").read_text(encoding="utf-8"))
    assert set(pins) == set(bi.DEFAULT_NAMES)
    resolved = bi.manifest_arguments(pins)
    assert "node:22-bookworm-slim" in resolved and all("@sha256:" in v for v in resolved.values())
    with pytest.raises(bi.BaseImageError, match="not pinned"):
        bi.read_pins("ARG NODE_IMAGE=node:22\nFROM x\n", ("NODE_IMAGE",))
    with pytest.raises(bi.BaseImageError, match="not a global ARG"):
        bi.read_pins("FROM x\n", ("NODE_IMAGE",))


# ------------------------------------------------------------------ release_tag ----------
def _published_registry() -> FakeRegistry:
    """Every variant of COMMIT published for both platforms, as the merge-push run leaves the registry."""
    reg = FakeRegistry()
    for variant, (amd, arm) in {"local": ("a", "b"), "als-dev": ("4", "5"), "als-prod": ("c", "d"),
                                "als-hub-dev": ("e", "f")}.items():
        for arch, ch in (("amd64", amd), ("arm64", arm)):
            reg.local[f"f2w-candidate:{variant}-{arch}"] = {
                "digest": digest(ch), "variant": variant, "revision": COMMIT,
                "layers": _entry("2" if arch == "amd64" else "3")["rootfs_layers"], "platform": f"linux/{arch}"}
        _publish_multi(reg, variant)
    return reg


def _release(reg: FakeRegistry, semver: str = "v0.1.3", commit: str = COMMIT) -> Dict[str, Any]:
    return rt.release(pc.Publisher(REPO_IMG, runner=reg), commit=commit, semver=semver, run_url="https://example.invalid/run",
                      actor="owner")


def test_release_tag_names_the_published_indexes_without_building_or_pushing() -> None:
    reg = _published_registry()
    before = len(reg.calls)
    record = _release(reg)
    for variant in rm.VARIANTS:
        index = reg.tags[f"{REPO_IMG}:sha-{COMMIT}-{variant}"]
        assert reg.tags[f"{REPO_IMG}:v0.1.3-{variant}"] == index
        assert record["variants"][variant] == {"tag": f"{REPO_IMG}:v0.1.3-{variant}", "digest": index, "created": True,
                                               "platform_digests": reg.index[index]}
    new_calls = reg.calls[before:]
    assert all(c[:3] == ["docker", "buildx", "imagetools"] for c in new_calls), new_calls
    assert len([c for c in new_calls if c[3] == "create"]) == len(rm.VARIANTS), "one re-tag per variant, nothing else written"
    assert not any(c[:2] in (["docker", "push"], ["docker", "tag"], ["docker", "build"]) for c in new_calls)


def test_release_tag_rerun_is_idempotent_and_a_moved_release_tag_refuses() -> None:
    reg = _published_registry()
    _release(reg)
    writes = len([c for c in reg.calls if c[:4] == ["docker", "buildx", "imagetools", "create"]])
    again = _release(reg)
    assert all(not v["created"] for v in again["variants"].values())
    assert len([c for c in reg.calls if c[:4] == ["docker", "buildx", "imagetools", "create"]]) == writes
    reg.tags[f"{REPO_IMG}:v0.1.3-als-dev"] = reg.tags[f"{REPO_IMG}:sha-{COMMIT}-local"]     # someone moved it
    with pytest.raises(rt.ReleaseRefused, match="never moved"):
        _release(reg)


def test_release_tag_on_an_unpublished_or_incomplete_commit_refuses_and_names_the_fix() -> None:
    with pytest.raises(rt.ReleaseRefused, match="never published.*push to main.*then create the release"):
        _release(FakeRegistry())
    reg = _published_registry()
    del reg.tags[f"{REPO_IMG}:sha-{COMMIT}-als-dev-arm64"]
    with pytest.raises(rt.ReleaseRefused, match="als-dev-arm64 is missing"):
        _release(reg)
    reg = _published_registry()
    index = reg.tags[f"{REPO_IMG}:sha-{COMMIT}-local"]
    reg.index[index] = {"linux/amd64": digest("a"), "linux/arm64": digest("e")}        # index over other images
    with pytest.raises(rt.ReleaseRefused, match="does not list exactly"):
        _release(reg)
    with pytest.raises(rt.ReleaseRefused, match="not a release tag"):
        _release(_published_registry(), semver="v1")
    with pytest.raises(rt.ReleaseRefused, match="not a full commit"):
        _release(_published_registry(), commit="abc")


def test_release_tag_cli_writes_the_record_and_fails_closed(tmp_path: Path, monkeypatch: Any) -> None:
    reg = _published_registry()
    publisher = pc.Publisher
    monkeypatch.setattr(pc, "Publisher", lambda repository: publisher(repository, runner=reg))
    out = tmp_path / "r" / "release-tags.json"
    assert rt.main(["--repository", REPO_IMG, "--commit", COMMIT, "--semver", "v0.1.3", "--out", str(out)]) == 0
    assert set(json.loads(out.read_text())["variants"]) == set(rm.VARIANTS)
    empty = FakeRegistry()
    monkeypatch.setattr(pc, "Publisher", lambda repository: publisher(repository, runner=empty))
    assert rt.main(["--repository", REPO_IMG, "--commit", COMMIT, "--semver", "v0.1.3", "--out", str(out)]) == 1

