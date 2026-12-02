"""Static rules for the image workflows (T24D). CI runs this in build-app.yml.

build-app.yml builds and checks the three variants of one commit and records them in a
release manifest; publish-image.yml publishes and promotes them under the approved O06 tag
rules (2026-10-30, owner decisions O-O6 D2.1-D2.10). These tests keep the security
properties from drifting:

* no pull_request_target or workflow_run, no secrets (not even ``secrets: inherit``),
  read-only pull requests, every action a reviewed full-SHA pin (no placeholders);
* publishing only on a push to the protected default branch or a protected vX.Y.Z tag (the
  candidates are built in the same run through a workflow_call of build-app.yml), and
  channel moves by dispatch, inside the literal GitHub environments ghcr-publish /
  ghcr-als-prod, after an O06_APPROVED check that fails closed and cannot be bypassed with
  always()/failure()/continue-on-error, with only the job's GITHUB_TOKEN and
  ``packages: write``;
* all three channels follow a push to main (D2.1); promotion is a re-tag, never a rebuild,
  and any published digest may reach :als-prod (D2.3); nothing deploys to a host;
* every built variant gets the tests/images and docker/profiles/README.md checks and its
  identity, the base-image digests (D2.9) and the binary report reference (D2.10) go into
  the release manifest.

Only the YAML is parsed; nothing here talks to GitHub or Docker.
"""

from __future__ import annotations

import importlib
import re
from pathlib import Path
from typing import Any, Dict, Iterator, List, Tuple

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
WORKFLOWS = REPO / ".github" / "workflows"
BUILD = WORKFLOWS / "build-app.yml"
PUBLISH = WORKFLOWS / "publish-image.yml"
DOCS = WORKFLOWS / "docs-deploy.yml"
OWNED = (BUILD, PUBLISH)
LEVEL = {"none": 0, "read": 1, "write": 2}
VARIANTS = ("local", "als-dev", "als-prod", "als-hub-dev")
PROPOSAL = REPO / "docs" / "migration" / "reviews" / "H6" / "o06_tag_rules_proposal.md"

SHA_PIN = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_./-]+@[0-9a-f]{40}$")
UNTRUSTED_EXPR = re.compile(
    r"\$\{\{\s*(inputs\.|github\.event\.|github\.head_ref|github\.ref_name|github\.actor|vars\.|"
    r"steps\.[^}]*outputs|needs\.[^}]*outputs)"
)
# Every action any workflow uses (all GitHub-owned actions/*; no third-party action), with
# the commit its tag pointed to when the pin was taken (T01, 2026-10-12). A new action or a
# moved pin must be added here after review; there are no placeholder pins. Docker build and
# push use the runner's docker CLI, so no docker/* action is used.
REVIEWED_ACTIONS = {
    # S1 (pixi environment cache): v5.0.5 (node24), reviewed 2026-12-01; pixi itself still comes from install_pixi.sh.
    "actions/cache": ("27d5ce7f107fe9357f9df03efb73ab90386fccae", "v5.0.5"),
    "actions/checkout": ("11d5960a326750d5838078e36cf38b85af677262", "v4"),
    "actions/setup-node": ("49933ea5288caeca8642d1e84afbd3f7d6820020", "v4"),
    "actions/setup-python": ("a26af69be951a213d495a4c3e4e4022e16d87065", "v5"),
    "actions/upload-artifact": ("ea165f8d65b6e75b540449e92b4886f43607fa02", "v4"),
}
PLACEHOLDER_SHA = re.compile(r"^(.)\1{39}$|^(0123456789abcdef){2}01234567$|^deadbeef", re.IGNORECASE)
GATE_BYPASS = re.compile(r"\b(always|failure|cancelled)\s*\(")
DEPLOY_WORDS = re.compile(r"\b(ansible|ansible-playbook|ssh|scp|rsync|kubectl|helm|docker\s+compose|"
                          r"docker-compose|systemctl)\b", re.IGNORECASE)


def load(path: Path) -> Dict[str, Any]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    # PyYAML (YAML 1.1) reads the bare key ``on`` as boolean True.
    if True in data:
        data["on"] = data.pop(True)
    return data


def triggers(wf: Dict[str, Any]) -> Dict[str, Any]:
    on = wf["on"]
    if isinstance(on, str):
        return {on: None}
    if isinstance(on, list):
        return {name: None for name in on}
    return dict(on)


def steps(wf: Dict[str, Any]) -> Iterator[Tuple[str, Dict[str, Any]]]:
    for job_id, job in wf["jobs"].items():
        for step in job.get("steps", []):
            yield job_id, step


def write_scopes(perms: Any) -> List[str]:
    if perms in (None, {}):
        return []
    if isinstance(perms, str):
        return ["*"] if perms == "write-all" else []
    return [scope for scope, level in perms.items() if level == "write"]


@pytest.fixture(scope="module")
def build() -> Dict[str, Any]:
    return load(BUILD)


@pytest.fixture(scope="module")
def publish() -> Dict[str, Any]:
    return load(PUBLISH)


# ---------------------------------------------------------------- every workflow ---------
@pytest.mark.parametrize("path", sorted(WORKFLOWS.glob("*.y*ml")), ids=lambda p: p.name)
def test_workflow_parses_and_never_uses_pull_request_target(path: Path) -> None:
    wf = load(path)
    assert wf.get("jobs"), path
    assert "pull_request_target" not in triggers(wf)
    assert "workflow_run" not in triggers(wf), "workflow_run would hand PR artifacts to a privileged run"


@pytest.mark.parametrize("path", sorted(WORKFLOWS.glob("*.y*ml")), ids=lambda p: p.name)
def test_every_action_is_pinned_to_a_full_commit_sha(path: Path) -> None:
    wf = load(path)
    refs = [step["uses"] for _, step in steps(wf) if "uses" in step]
    refs += [job["uses"] for job in wf["jobs"].values() if "uses" in job]
    unpinned = [r for r in refs if not r.startswith("./") and not SHA_PIN.match(r)]
    assert not unpinned, f"{path.name}: actions not pinned to a 40-hex SHA: {unpinned}"
    assert not [r for r in refs if r.startswith("docker://")], "docker:// actions are not digest-reviewed"


@pytest.mark.parametrize("path", sorted(WORKFLOWS.glob("*.y*ml")), ids=lambda p: p.name)
def test_every_action_is_a_reviewed_pin_not_a_placeholder(path: Path) -> None:
    wf = load(path)
    refs = [step["uses"] for _, step in steps(wf) if "uses" in step]
    refs += [job["uses"] for job in wf["jobs"].values() if "uses" in job]
    for ref in refs:
        if ref.startswith("./"):
            continue
        name, _, sha = ref.partition("@")
        assert not PLACEHOLDER_SHA.search(sha), f"{path.name}: placeholder pin {ref}"
        assert name in REVIEWED_ACTIONS, f"{path.name}: {name} is not a reviewed action"
        assert sha == REVIEWED_ACTIONS[name][0], f"{path.name}: {ref} is not the reviewed pin"
    text = path.read_text(encoding="utf-8")
    for name, (sha, tag) in REVIEWED_ACTIONS.items():
        for line in text.splitlines():
            if f"uses: {name}@{sha}" in line:
                assert line.rstrip().endswith(f"# {tag}"), f"{path.name}: the pin comment names the tag: {line}"


# ---------------------------------------------------------------- owned workflows --------
@pytest.mark.parametrize("path", OWNED, ids=lambda p: p.name)
def test_no_job_inherits_or_passes_secrets(path: Path) -> None:
    for job_id, job in load(path)["jobs"].items():
        assert "secrets" not in job, f"{path.name}:{job_id} passes secrets"
        for step in job.get("steps", []):
            assert "secrets" not in str(step.get("with") or {}), f"{path.name}:{job_id}"


@pytest.mark.parametrize("path", OWNED, ids=lambda p: p.name)
def test_no_secret_is_referenced(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    assert "secrets." not in text and "secrets[" not in text
    text = yaml.safe_dump(load(path))  # comments may name what is kept out; the workflow itself may not
    for name in ("CBORG", "TILED_API_KEY", "TILED_WRITER", "OPENAI", "ANTHROPIC", "HF_TOKEN"):
        assert name not in text, f"{path.name} mentions runtime credential {name}"


@pytest.mark.parametrize("path", OWNED, ids=lambda p: p.name)
def test_run_scripts_take_untrusted_values_only_through_env(path: Path) -> None:
    for job_id, step in steps(load(path)):
        script = step.get("run", "")
        assert not UNTRUSTED_EXPR.search(script), f"{path.name}:{job_id} interpolates into a shell: {step.get('name')}"


@pytest.mark.parametrize("path", OWNED, ids=lambda p: p.name)
def test_no_host_deployment(path: Path) -> None:
    wf = load(path)
    for job_id, step in steps(wf):
        assert not DEPLOY_WORDS.search(step.get("run", "")), f"{path.name}:{job_id} deploys: {step.get('name')}"
    for job in wf["jobs"].values():
        env = job.get("environment")
        assert not (isinstance(env, dict) and env.get("url")), "no environment points at a host"
    assert "docker run" not in PUBLISH.read_text(encoding="utf-8")


@pytest.mark.parametrize("path", OWNED, ids=lambda p: p.name)
def test_checkouts_do_not_persist_credentials_where_not_needed(path: Path) -> None:
    for job_id, step in steps(load(path)):
        if str(step.get("uses", "")).startswith("actions/checkout@"):
            assert (step.get("with") or {}).get("persist-credentials") is False, f"{path.name}:{job_id}"


# ---------------------------------------------------------------- build-app.yml ----------
def test_build_runs_for_prs_with_read_only_permissions(build: Dict[str, Any]) -> None:
    on = triggers(build)
    assert set(on) == {"push", "pull_request", "workflow_dispatch", "workflow_call"}
    # forge_merge pushes are validated by forge-merge-ci.yml; images are built there only by dispatch.
    assert set(on["pull_request"]["branches"]) == {"main"}
    assert set(on["push"]["branches"]) == {"main"}
    assert "tags" not in on["push"], "v* tags are built inside publish-image.yml's call"
    assert on["workflow_call"]["inputs"]["publish_candidate"]["type"] == "boolean"
    assert on["workflow_call"].get("secrets") is None
    assert build["permissions"] == {"contents": "read"}
    for job_id, job in build["jobs"].items():
        # No write scope anywhere: publish-image.yml calls this workflow with contents: read, and a called
        # workflow may not ask for more than its caller grants (the v0.1.0 run failed at parse time on this).
        assert write_scopes(job.get("permissions")) == [], f"{job_id}: a write scope would break the publish call"
        assert "environment" not in job, f"{job_id}: build jobs need no environment"
        assert "id-token" not in (job.get("permissions") or {})


def test_main_commits_are_built_once_inside_the_publish_call(build: Dict[str, Any]) -> None:
    """D2.1: a push to main publishes; the images are built by publish-image.yml's workflow_call
    (publish_candidate=true); the standalone main run has no job left (S1 removed the duplicate legacy test job)."""
    static = build["jobs"]["image-static-tests"]["if"]
    assert "github.event_name != 'push'" in static and "github.ref != 'refs/heads/main'" in static
    assert "inputs.publish_candidate" in static
    assert "if" not in build["jobs"]["build-candidates"], "inherits the skip through needs"
    assert "test" not in build["jobs"], "the unit suite runs once per PR, in forge-merge-ci.yml python-baseline-suite"


def test_build_never_logs_in_pushes_or_publishes(build: Dict[str, Any]) -> None:
    text = BUILD.read_text(encoding="utf-8")
    for word in ("docker login", "docker push", "imagetools create", "packages:", "--push", "ghcr.io/"):
        if word == "ghcr.io/":
            # Only the manifest's intended repository name, never a push target.
            assert text.count("ghcr.io/") == 1 and 'echo "ghcr.io/$OWNER/fair2wise"' in text
            continue
        assert word not in text, word
    assert "github.token" not in text and "GITHUB_TOKEN" not in text


def test_build_builds_all_three_variants_from_one_commit(build: Dict[str, Any]) -> None:
    job = build["jobs"]["build-candidates"]
    assert job["needs"] == "image-static-tests"
    build_script = next(s["run"] for s in job["steps"] if s.get("name", "").startswith("Build the three variants"))
    assert "for variant in local als-dev als-prod als-hub-dev" in build_script
    assert '--target "$variant"' in build_script
    assert "--label \"org.opencontainers.image.revision=$GITHUB_SHA\"" in build_script
    assert "--provenance=false" in build_script and "--sbom=false" in build_script
    assert "--secret" not in build_script and "--ssh" not in build_script
    # Base images and pixi come from the digest-pinned ARG defaults of the Dockerfile, not from the workflow.
    assert "--build-arg" not in build_script
    assert '--platform "$PLATFORM"' in build_script and '-t "$CANDIDATE:$variant-$ARCH"' in build_script
    # The single checkout is the commit under test; nothing else is checked out.
    checkouts = [s for s in job["steps"] if str(s.get("uses", "")).startswith("actions/checkout@")]
    assert len(checkouts) == 1 and "ref" not in (checkouts[0].get("with") or {})


def test_static_image_tests_run_before_any_build(build: Dict[str, Any]) -> None:
    job = build["jobs"]["image-static-tests"]
    run = "\n".join(s.get("run", "") for s in job["steps"])
    assert "pytest tests/images tests/ci" in run
    assert "env -i" in run and "test ! -e .env" in run


def test_every_variant_gets_the_post_build_checks(build: Dict[str, Any]) -> None:
    job = build["jobs"]["build-candidates"]
    run = next(s["run"] for s in job["steps"] if s.get("name", "").startswith("Post-build checks"))
    assert "for variant in local als-dev als-prod als-hub-dev" in run
    assert "scripts/ci/image_checks.py --variant \"$variant\"" in run
    assert "--commit \"$GITHUB_SHA\"" in run and "--tiled-version" in run
    assert "exit \"$status\"" in run, "a failed variant fails the job"


def test_release_manifest_artifact_and_trusted_only_images(build: Dict[str, Any]) -> None:
    job = build["jobs"]["build-candidates"]
    manifest = next(s for s in job["steps"] if s.get("name", "").startswith("Release manifest"))
    for variant in VARIANTS:
        assert f"checks-{variant}.json" in manifest["run"]
    # D2.9: the resolved base-image references go into the manifest; D2.10: the newest binary
    # report is referenced (information only).
    assert "candidate/manifest/base-images.txt" in manifest["run"] and '--platform "$PLATFORM"' in manifest["run"]
    pull = next(s["run"] for s in job["steps"] if s.get("name", "").startswith("Pull the Dockerfile"))
    assert "scripts/ci/base_images.py" in pull and '--platform "$PLATFORM"' in pull
    assert "--binary-report latest" in manifest["run"]
    uploads = [s for s in job["steps"] if str(s.get("uses", "")).startswith("actions/upload-artifact@")]
    by_name = {s["with"]["name"]: s for s in uploads}
    assert set(by_name) == {"release-manifest-${{ matrix.arch }}", "release-images-${{ matrix.arch }}"}
    by_name = {k.split("-${{")[0]: v for k, v in by_name.items()}
    assert all(s["with"]["retention-days"] == 90 for s in uploads), "D2.7: GitHub's maximum, nothing shorter"
    assert by_name["release-images"]["if"] == "github.event_name != 'pull_request'"
    save = next(s for s in job["steps"] if s.get("name", "").startswith("Save the tested images"))
    assert save["if"] == "github.event_name != 'pull_request'"
    assert all(f'"$CANDIDATE:{v}-$ARCH"' in save["run"] for v in VARIANTS)


def test_images_are_built_natively_on_both_architectures_without_qemu(build: Dict[str, Any]) -> None:
    """K3s pilot: linux/amd64 on ubuntu-latest and linux/arm64 on the native arm64 runner; no emulation,
    no new action (the runner's docker builds; every action stays one of the reviewed SHA pins)."""
    job = build["jobs"]["build-candidates"]
    assert job["runs-on"] == "${{ matrix.runner }}"
    assert job["strategy"]["fail-fast"] is False, "one platform failing must not hide the other's result"
    matrix = {m["platform"]: (m["arch"], m["runner"]) for m in job["strategy"]["matrix"]["include"]}
    assert matrix == {"linux/amd64": ("amd64", "ubuntu-latest"), "linux/arm64": ("arm64", "ubuntu-24.04-arm")}
    text = BUILD.read_text(encoding="utf-8") + PUBLISH.read_text(encoding="utf-8")
    for word in ("qemu", "binfmt", "setup-qemu", "docker/setup-buildx", "build-push-action"):
        assert word not in text.lower(), word
    assert job["env"] == {"PLATFORM": "${{ matrix.platform }}", "ARCH": "${{ matrix.arch }}"}
    # The post-build checks and the release manifest run per platform and record it.
    checks = next(s["run"] for s in job["steps"] if s.get("name", "").startswith("Post-build checks"))
    assert '--image "$CANDIDATE:$variant-$ARCH"' in checks


def test_publish_joins_both_platforms_into_one_index(publish: Dict[str, Any]) -> None:
    run = "\n".join(s.get("run", "") for s in publish["jobs"]["publish"]["steps"])
    assert "for arch in amd64 arm64" in run
    assert '-n "release-manifest-$arch"' in run and '-n "release-images-$arch"' in run
    assert '--platform "linux/$arch"' in run
    assert ("--manifest candidate/amd64/manifest/release-manifest.json "
            "candidate/arm64/manifest/release-manifest.json") in run
    assert "docker load" in run and "docker build" not in run


def test_main_side_effects_stay_main_only(build: Dict[str, Any]) -> None:
    """The Pages deploy lives in docs-deploy.yml (push to main only, its own contents: write); build-app.yml
    has no job that writes anywhere."""
    assert "docs-deploy" not in build["jobs"]
    assert "gh-deploy" not in "\n".join(step.get("run", "") for _, step in steps(build)), "no build job deploys the site"
    docs = load(DOCS)
    assert triggers(docs) == {"push": {"branches": ["main"]}}
    assert "workflow_call" not in triggers(docs), "a called workflow would carry its write scope into the caller"
    assert docs["permissions"] == {"contents": "read"}
    assert set(docs["jobs"]) == {"docs-deploy"}
    deploy = docs["jobs"]["docs-deploy"]
    assert deploy["if"] == "github.event_name == 'push' && github.ref == 'refs/heads/main'"
    assert deploy["permissions"] == {"contents": "write"}, "gh-deploy pushes the gh-pages branch; nothing more"
    assert "id-token" not in deploy["permissions"] and "pages" not in deploy["permissions"]
    assert "secrets" not in deploy and "environment" not in deploy
    runs = "\n".join(s.get("run", "") for s in deploy["steps"])
    assert "mkdocs build --strict" in runs and "mkdocs gh-deploy" in runs
    assert runs.index("mkdocs build --strict") < runs.index("mkdocs gh-deploy"), "a broken site is never deployed"


def _granted(workflow: Dict[str, Any], job: Dict[str, Any]) -> Dict[str, str]:
    perms = job.get("permissions", workflow.get("permissions"))
    if perms == "read-all":
        return {"*": "read"}
    if perms == "write-all":
        return {"*": "write"}
    return dict(perms or {})


def _fits(scope: str, level: str, granted: Dict[str, str]) -> bool:
    have = granted.get(scope, granted.get("*", "none"))
    return LEVEL[level] <= LEVEL[have]


def test_every_reusable_workflow_call_fits_inside_its_callers_permissions() -> None:
    """GitHub rejects the whole calling workflow at parse time when any job of a called workflow asks for a scope
    the calling job does not grant (v0.1.0: docs-deploy's contents: write inside build-app.yml, called by
    publish-image.yml with contents: read; no run, no gate, nothing published). Checked for every
    ``uses: ./...`` job in every workflow, against the calling job's own permissions block, which must be explicit."""
    calls = 0
    for path in sorted(WORKFLOWS.glob("*.y*ml")):
        caller = load(path)
        for job_id, job in caller["jobs"].items():
            uses = str(job.get("uses", ""))
            if not uses.startswith("./"):
                continue
            calls += 1
            assert "permissions" in job, f"{path.name}:{job_id} calls {uses} without an explicit permissions block"
            granted = _granted(caller, job)
            callee = load(REPO / uses)
            for callee_id, callee_job in callee["jobs"].items():
                asked = _granted(callee, callee_job)
                for scope, level in asked.items():
                    assert _fits(scope, level, granted), (
                        f"{path.name}:{job_id} grants {granted} but {uses}:{callee_id} asks {scope}: {level}")
    assert calls == 1, "publish-image.yml -> build-app.yml is the only reusable-workflow call"


# ---------------------------------------------------------------- publish-image.yml ------
WRITERS = ("publish", "publish-als-prod", "release-tag", "release-hub-channel", "promote", "promote-als-prod")


def test_publish_runs_on_main_and_release_tags_and_promotes_by_dispatch(publish: Dict[str, Any]) -> None:
    """D2.1: a push to main (or a v* tag) publishes; dispatch only moves a channel."""
    on = triggers(publish)
    assert set(on) == {"push", "workflow_dispatch"}
    assert on["push"] == {"branches": ["main"], "tags": ["v*"]}
    assert set(on["workflow_dispatch"]["inputs"]) == {"variant", "digest", "rollback", "reason"}
    assert "pull_request" not in on and "schedule" not in on
    assert publish["permissions"] == {}
    for job_id in WRITERS:
        # One registry writer at a time; a running publication or promotion is never cancelled.
        assert publish["jobs"][job_id]["concurrency"] == {"group": "publish-image-ghcr", "cancel-in-progress": False}


def test_candidates_are_built_in_the_same_run_by_build_app(publish: Dict[str, Any]) -> None:
    job = publish["jobs"]["candidate"]
    assert job["uses"] == "./.github/workflows/build-app.yml"
    assert job["with"] == {"publish_candidate": True}
    branch_push = "github.event_name == 'push' && github.ref_type == 'branch'"
    assert job["needs"] == "gate" and job["if"] == branch_push
    assert job["permissions"] == {"contents": "read"} and "secrets" not in job
    assert publish["jobs"]["publish"]["needs"] == ["gate", "candidate"]
    assert publish["jobs"]["publish-als-prod"]["needs"] == ["gate", "publish"]
    for job_id in ("publish", "publish-als-prod"):
        assert publish["jobs"][job_id]["if"] == branch_push, "only a push to main builds or pushes layers"


def test_a_release_tag_retags_the_published_commit_and_builds_nothing(publish: Dict[str, Any]) -> None:
    """D2.5 after 2026-12-01: a vX.Y.Z tag names the bytes the merge push published; it never rebuilds them (a rebuild
    is not byte-identical and met the immutability refusal)."""
    job = publish["jobs"]["release-tag"]
    assert job["if"] == "github.event_name == 'push' && github.ref_type == 'tag'"
    assert job["needs"] == "gate" and job["environment"] == "ghcr-publish"
    assert "candidate" not in job["needs"], "no build on the tag path"
    run = "\n".join(s.get("run", "") for s in job["steps"])
    assert "scripts/ci/release_tag.py" in run and "docker build" not in run and "docker push" not in run
    assert "docker load" not in run and "publish_candidate.py" not in run and "promote_channel.py" not in run
    assert '^{commit}' in run, "an annotated tag is peeled to its commit"
    names = [s.get("name", "") for s in job["steps"]]
    assert names.index("Log in to ghcr.io with the job token") < next(i for i, n in enumerate(names) if n.startswith("Re-tag"))
    script = PUBLISH.read_text(encoding="utf-8")
    assert "github.ref_type == 'tag'" in script and "release-tags" in script


def test_gate_fails_closed_on_o06_and_protected_ref(publish: Dict[str, Any]) -> None:
    gate = publish["jobs"]["gate"]
    assert write_scopes(gate.get("permissions")) == []
    approval = gate["steps"][0]
    assert approval["env"] == {"O06_APPROVED": "${{ vars.O06_APPROVED }}"}
    assert '[ "$O06_APPROVED" != "true" ]' in approval["run"] and "exit 1" in approval["run"]
    ref = next(s for s in gate["steps"] if s.get("id") == "ref")
    assert ref["env"]["REF_PROTECTED"] == "${{ github.ref_protected }}"
    assert ref["env"]["DEFAULT_BRANCH"] == "${{ github.event.repository.default_branch }}"
    assert '"refs/heads/$DEFAULT_BRANCH"' in ref["run"] and "^v[0-9]+" in ref["run"]


def test_every_writer_job_is_gated_and_in_an_environment(publish: Dict[str, Any]) -> None:
    writers = {k: j for k, j in publish["jobs"].items() if k not in ("gate", "candidate")}
    assert set(writers) == set(WRITERS)
    for job_id, job in writers.items():
        needs = job["needs"] if isinstance(job["needs"], list) else [job["needs"]]
        assert "gate" in needs, job_id
        assert job["environment"] in ("ghcr-publish", "ghcr-als-prod"), job_id
        assert write_scopes(job["permissions"]) == ["packages"], job_id
        assert set(job["permissions"]) <= {"contents", "actions", "packages"}, job_id
        assert job["permissions"]["contents"] == "read"
        assert any(s.get("env", {}).get("O06_APPROVED") == "${{ vars.O06_APPROVED }}"
                   and s.get("run") == 'test "$O06_APPROVED" = "true"' for s in job["steps"]), job_id
    assert writers["promote-als-prod"]["environment"] == "ghcr-als-prod"
    assert "inputs.variant == 'als-prod'" in writers["promote-als-prod"]["if"]
    assert "workflow_dispatch" in writers["promote-als-prod"]["if"] and "workflow_dispatch" in writers["promote"]["if"]
    assert writers["promote"]["environment"] == "ghcr-publish"
    assert "als-prod" not in writers["promote"]["if"].replace("inputs.variant == 'als-dev'", "")
    assert "inputs.variant == 'als-hub-dev'" in writers["promote"]["if"]
    # The gate job itself never writes and has no token-bearing step.
    assert write_scopes(publish["jobs"]["gate"].get("permissions")) == []


def test_the_gate_cannot_be_bypassed(publish: Dict[str, Any]) -> None:
    gate = publish["jobs"]["gate"]
    assert "if" not in gate and "continue-on-error" not in gate
    assert not [s for s in gate["steps"] if "if" in s or "continue-on-error" in s]
    for job_id, job in publish["jobs"].items():
        if job_id == "gate":
            continue
        # A writer that ran on always()/failure() would start although the gate failed.
        assert not GATE_BYPASS.search(str(job.get("if", ""))), job_id
        assert "continue-on-error" not in job, job_id
        if "uses" in job:
            continue  # the reusable build call has no steps and no registry access
        for step in job["steps"]:
            if step.get("run") == 'test "$O06_APPROVED" = "true"':
                assert "if" not in step and "continue-on-error" not in step, job_id
        # The O06 re-check comes before the registry login.
        names = [s.get("run", "") for s in job["steps"]]
        o06 = names.index('test "$O06_APPROVED" = "true"')
        login = next(i for i, r in enumerate(names) if "docker login" in r)
        assert o06 < login, job_id


def test_environments_are_the_two_named_approval_boundaries(publish: Dict[str, Any]) -> None:
    envs = {job_id: job.get("environment") for job_id, job in publish["jobs"].items()}
    assert envs == {"gate": None, "candidate": None, "publish": "ghcr-publish", "publish-als-prod": "ghcr-als-prod",
                    "release-tag": "ghcr-publish", "release-hub-channel": "ghcr-publish", "promote": "ghcr-publish", "promote-als-prod": "ghcr-als-prod"}
    # Literal names: an expression could pick an unprotected environment at run time.
    assert all(e is None or "${{" not in e for e in envs.values())


def test_only_the_job_token_logs_in_to_ghcr(publish: Dict[str, Any]) -> None:
    logins = [(j, s) for j, s in steps(publish) if "docker login" in s.get("run", "")]
    assert {j for j, _ in logins} == set(WRITERS)
    for _, step in logins:
        assert step["env"]["GH_TOKEN"] == "${{ github.token }}"
        assert step["run"] == 'printf \'%s\' "$GH_TOKEN" | docker login ghcr.io -u "$ACTOR" --password-stdin'
    tokens = [(j, s.get("name")) for j, s in steps(publish) if "github.token" in str(s.get("env", {}))]
    assert all(j != "gate" for j, _ in tokens)


def test_publish_never_rebuilds_and_verifies_the_tested_bytes(publish: Dict[str, Any]) -> None:
    text = PUBLISH.read_text(encoding="utf-8")
    for word in ("docker build", "buildx build", "build-push-action", "docker/setup-buildx"):
        assert word not in text, word
    job = publish["jobs"]["publish"]
    run = "\n".join(s.get("run", "") for s in job["steps"])
    # Only this run's own artifacts (built by the candidate job of the same commit) are published.
    assert 'gh run download "$GITHUB_RUN_ID"' in run and "build_run_id" not in PUBLISH.read_text(encoding="utf-8")
    assert "-n \"release-manifest-$arch\"" in run and "-n \"release-images-$arch\"" in run
    assert '--commit "$GITHUB_SHA"' in run
    assert run.index("release_manifest.py verify") < run.index("docker load") < run.index("--inspect")
    assert run.index("--inspect") < run.index("publish_candidate.py") < run.index("promote_channel.py")


def test_all_three_channels_follow_a_push_to_main(publish: Dict[str, Any]) -> None:
    """D2.1 and D2.3: :local and :als-dev move in ghcr-publish, :als-prod in ghcr-als-prod, all from
    the digests this run published; no dev-before-prod precondition anywhere."""
    publish_run = "\n".join(s.get("run", "") for s in publish["jobs"]["publish"]["steps"])
    assert "for variant in local als-dev; do" in publish_run
    assert '["variants"][sys.argv[2]]["digest"]' in publish_run and "--rollback false" in publish_run
    assert not any("als-hub-dev" in s.get("name", "") for s in publish["jobs"]["publish"]["steps"]), \
        ":als-hub-dev does not move on a push to main"
    hub_job = publish["jobs"]["release-hub-channel"]
    assert hub_job["if"] == "github.event_name == 'push' && github.ref_type == 'tag'"
    assert hub_job["needs"] == ["gate", "release-tag"]
    hub_step = next(s for s in hub_job["steps"] if "Move :als-hub-dev" in s.get("name", ""))
    assert "--variant als-hub-dev" in hub_step["run"] and "--rollback false" in hub_step["run"]
    prod_run = "\n".join(s.get("run", "") for s in publish["jobs"]["publish-als-prod"]["steps"])
    assert "-n release-publication" in prod_run
    assert '["variants"]["als-prod"]["digest"]' in prod_run and "--variant als-prod" in prod_run
    for text in (PUBLISH.read_text(encoding="utf-8"), (REPO / "scripts/ci/promote_channel.py").read_text(encoding="utf-8")):
        assert "als-dev first" not in text and "staged with :als-dev" not in text


def test_promotion_is_a_retag_of_a_published_digest(publish: Dict[str, Any]) -> None:
    for job_id in WRITERS:
        if job_id == "release-tag":
            continue   # names a published commit; moves no channel (test_a_release_tag_retags_the_published_commit...)
        job = publish["jobs"][job_id]
        run = "\n".join(s.get("run", "") for s in job["steps"])
        assert "scripts/ci/promote_channel.py" in run
        # Dispatch takes the digest from the validated input; a push from this run's publication record.
        assert ('--digest "$DIGEST"' in run) if job_id.startswith("promote") else ('--digest "$digest"' in run)
        checkout = next(s for s in job["steps"] if str(s.get("uses", "")).startswith("actions/checkout@"))
        assert checkout["with"]["fetch-depth"] == 0, "ancestry checks need history"


def test_inputs_are_validated_before_any_writer(publish: Dict[str, Any]) -> None:
    validate = next(s for s in publish["jobs"]["gate"]["steps"] if s.get("name") == "Validate the inputs")
    assert "^sha256:[0-9a-f]{64}$" in validate["run"]
    assert "a rollback needs a reason" in validate["run"]
    assert validate["env"]["EVENT"] == "${{ github.event_name }}"
    assert "takes no variant or digest" in validate["run"], "a push ignores stray inputs"


# ---------------------------------------------------------------- O06 rules -------------
def test_o06_rules_are_approved_and_the_workflow_says_so() -> None:
    text = PROPOSAL.read_text(encoding="utf-8")
    assert "APPROVED 2026-10-30" in text and "O-O6" in text and "owner_decisions.md" in text
    assert "not approved" not in text.lower().replace("not approved by", "")
    assert "O06_APPROVED" in text
    for topic in ("sha-<commit>-<variant>", "v<MAJOR>.<MINOR>.<PATCH>-<variant>", ":als-prod", "Rollback",
                  "imagetools create", "T24E", "ghcr.io/fair2wise/fair2wise", "amd64"):
        assert topic in text, topic
    for decision in (f"D2.{n}" for n in range(1, 11)):
        assert decision in text, decision
    workflow = PUBLISH.read_text(encoding="utf-8")
    assert "APPROVED (2026-10-30, owner decisions O-O6" in workflow
    assert "NOT ACTIVE UNTIL" not in workflow and "the owner sets the variable" in workflow


# ---------------------------------------------------------------- forge-merge-ci.yml ------
# T28B (audit AUD-09): the validation workflow runs the Tiled-backed suites against the
# owner-pinned 0.2.21 wheel in an isolated venv, and the full suite is gated by
# compare_known_failures instead of hiding failures behind ``|| true``.
FORGE_CI = WORKFLOWS / "forge-merge-ci.yml"


@pytest.fixture(scope="module")
def forge_ci() -> Dict[str, Any]:
    return load(FORGE_CI)


def _job_script(job: Dict[str, Any]) -> str:
    return "\n".join(s.get("run", "") for s in job["steps"])


def test_tiled_job_installs_the_owner_pinned_wheel_into_its_own_locked_environment(forge_ci: Dict[str, Any]) -> None:
    from app.modules.deployment.tiled_config import PINNED_TILED_VERSION, PINNED_TILED_WHEEL_SHA256

    job = forge_ci["jobs"]["python-tiled-suites"]
    assert job["needs"] == "guard" and "environment" not in job and "secrets" not in job
    install = next(s["run"] for s in job["steps"] if s.get("name", "").startswith("Isolated Tiled"))
    # The owner pin (O-T1) is asserted against pixi.lock before anything is installed, and the
    # install is --locked: no byte outside the lock (whose entries carry sha256) is accepted.
    assert f'grep -q "sha256: {PINNED_TILED_WHEEL_SHA256}" pixi.lock' in install
    assert "pixi install --locked -e tiled-server" in install
    assert install.index("grep -q") < install.index("pixi install"), "check first, install second"
    assert "pip" not in install, "no unlocked install path"
    assert f"tiled.__version__ != '{PINNED_TILED_VERSION}'" in install
    # The server goes into its own pixi environment only; the app environment never gets tiled.
    assert ".pixi/envs/tiled-server" in install
    for step in job["steps"]:
        run = step.get("run", "")
        if "-e dev" in run:
            assert "tiled" not in run.lower()


def test_ci_installs_pixi_from_the_pinned_checksummed_script_not_a_new_action() -> None:
    """Every workflow action stays a reviewed pin; pixi comes from scripts/ci/install_pixi.sh, whose
    release digest is pinned and verified before the binary runs, at the version of pixi.lock/Dockerfile."""
    script = (REPO / "scripts/ci/install_pixi.sh").read_text(encoding="utf-8")
    version = re.search(r'^PIXI_VERSION="([\d.]+)"', script, re.M).group(1)
    # one pinned sha256 per supported architecture (the arm64 jobs run on native aarch64 runners)
    assert len(re.findall(r'^\s+PIXI_SHA256="[0-9a-f]{64}"', script, re.M)) == 2
    assert "pixi-x86_64-unknown-linux-musl" in script and "pixi-aarch64-unknown-linux-musl" in script
    assert tuple(int(p) for p in version.split(".")) >= (0, 82, 1)  # eMudhra CA certificate-validation fix
    assert "sha256sum -c -" in script and script.index("sha256sum -c") < script.index("chmod +x")
    code = "\n".join(line for line in script.splitlines() if not line.lstrip().startswith("#"))
    assert not re.search(r"\|\s*(sh|bash)\b", code) and "bash -c" not in code  # never curl | sh
    dockerfile = (REPO / "Dockerfile").read_text(encoding="utf-8")
    assert "FROM ${PIXI_IMAGE} AS pixi-app" in dockerfile
    assert re.search(rf"^ARG PIXI_IMAGE=ghcr\.io/prefix-dev/pixi:{re.escape(version)}@sha256:[0-9a-f]{{64}}$", dockerfile, re.M)
    for wf in ("forge-merge-ci.yml", "build-app.yml"):
        text = (WORKFLOWS / wf).read_text(encoding="utf-8")
        assert "scripts/ci/install_pixi.sh" in text and "pixi install --locked" in text, wf
        assert "pip install" not in text and "-r requirements" not in text, wf


def test_tiled_job_and_dockerfile_install_the_same_lock(forge_ci: Dict[str, Any]) -> None:
    """D3.14: CI resolves the Tiled server environment from the same pixi.lock environment as the image."""
    from app.modules.deployment.tiled_config import PINNED_TILED_VERSION, PINNED_TILED_WHEEL_SHA256

    job = forge_ci["jobs"]["python-tiled-suites"]
    install = next(s["run"] for s in job["steps"] if s.get("name", "").startswith("Isolated Tiled"))
    dockerfile = (REPO / "Dockerfile").read_text(encoding="utf-8")
    assert "pixi install --locked -e tiled-server" in dockerfile
    assert "pixi install --locked -e tiled-server" in install
    assert "COPY pixi.toml pixi.lock ./" in dockerfile
    text = (REPO / "pixi.lock").read_text(encoding="utf-8")
    assert f"tiled-{PINNED_TILED_VERSION}-py3-none-any.whl" in text and PINNED_TILED_WHEEL_SHA256 in text


def test_tiled_job_runs_every_tiled_marked_test_with_the_isolated_interpreter(forge_ci: Dict[str, Any]) -> None:
    """S2: the Tiled job selects by the ``tiled`` marker (tests/conftest.py), not by directory, in three shards; the
    unit shards deselect the same marker, so every Tiled-backed test runs exactly once wherever it lives."""
    job = forge_ci["jobs"]["python-tiled-suites"]
    assert job["strategy"]["matrix"]["shard"] == [1, 2, 3] and job["strategy"]["fail-fast"] is False
    step = next(s for s in job["steps"] if s.get("name") == "Tiled-backed suites")
    run = step["run"]
    assert step["env"] == {"SHARD": "${{ matrix.shard }}/3"} and 'F2W_SHARD="$SHARD"' in run
    assert "-p scripts.ci.pytest_shard" in run
    assert "env -i" in run, "no ambient environment reaches the servers"
    assert 'F2W_TILED_PYTHON="$PWD/.pixi/envs/tiled-server/bin/python"' in run
    assert '-m "tiled and not slow"' in run
    assert "|| true" not in run and "continue-on-error" not in job
    assert "--junitxml=tiled.xml" in run
    upload = next(s for s in job["steps"] if str(s.get("uses", "")).startswith("actions/upload-artifact@"))
    assert upload["with"] == {"name": "tiled-junit-${{ matrix.shard }}", "path": "tiled.xml"} and upload["if"] == "always()"
    unit = next(s["run"] for s in forge_ci["jobs"]["python-baseline-suite"]["steps"]
                if s.get("name", "").startswith("Unit tests, shard"))
    assert '-m "not slow and not docling and not tiled"' in unit


def test_the_tiled_marker_is_applied_and_guarded_in_the_root_conftest() -> None:
    conftest = (REPO / "tests" / "conftest.py").read_text(encoding="utf-8")
    assert "item.add_marker(pytest.mark.tiled)" in conftest and "def pytest_runtest_makereport" in conftest
    assert "tiled:" in (REPO / "pytest.ini").read_text(encoding="utf-8")
    assert "F2W_TILED_PYTHON" not in conftest, "the root conftest must not match its own needles"


def test_forge_ci_never_names_a_central_tiled_or_a_credential(forge_ci: Dict[str, Any]) -> None:
    text = yaml.safe_dump(forge_ci)
    for word in ("TILED_API_KEY", "TILED_WRITER", "CBORG", "tiled.als", "als.lbl.gov", "8765", "8011", "secrets."):
        assert word not in text, word
    for job_id, job in forge_ci["jobs"].items():
        for step in job.get("steps", []):
            assert not DEPLOY_WORDS.search(step.get("run", "")), f"{job_id}: {step.get('name')}"


def test_full_suite_is_gated_by_compare_known_failures_not_hidden(forge_ci: Dict[str, Any]) -> None:
    job = forge_ci["jobs"]["python-baseline-suite"]
    assert "|| true" not in _job_script(job)
    assert "continue-on-error" not in job and not [s for s in job["steps"] if "continue-on-error" in s]
    names = [s.get("name", "") for s in job["steps"]]
    full = next(s for s in job["steps"] if s.get("name", "").startswith("Unit tests, shard"))
    gate = next(s for s in job["steps"] if s.get("name", "").startswith("Compare with the known-failure set"))
    assert names.index(full["name"]) < names.index(gate["name"])
    assert "--junitxml=full.xml" in full["run"]
    assert '-m "not slow and not docling and not tiled"' in full["run"] and "-p scripts.ci.pytest_shard" in full["run"] and "PYTHONPATH" not in full["run"]
    assert 'test -s full.xml || exit "$status"' in full["run"], "a run that produced no report fails outright"
    assert gate["run"] == (
        "python scripts/ci/compare_known_failures.py full.xml docs/migration/reviews/H0/known_failures.json"
    )
    assert "if" not in gate


def test_known_failure_set_is_empty_since_the_splash_wipe_path_was_retired() -> None:
    """T18E (Q11): the last known failure was the splash wipe test; the wipe path no longer exists."""
    known = yaml.safe_load((REPO / "docs/migration/reviews/H0/known_failures.json").read_text(encoding="utf-8"))
    assert known["known_failures"] == []
    assert not hasattr(importlib.import_module("app.modules.f2w_agent.kg_update"), "splash_reimport")


# ---------------------------------------------------------------- the push / nightly split ----
HEAVY_JOBS = ("python-tiled-suites", "python-nightly-full", "playwright-mocked")
PUSH_JOBS = ("guard", "python-contracts", "python-baseline-suite", "python-quality", "import-closure",
             "frontend", "docs-build")


def test_push_path_is_concurrency_cancelled_and_every_job_is_bounded(forge_ci: Dict[str, Any]) -> None:
    assert forge_ci["concurrency"] == {
        "group": "${{ github.workflow }}-${{ github.ref }}", "cancel-in-progress": True}
    for job_id in PUSH_JOBS:
        assert forge_ci["jobs"][job_id].get("timeout-minutes", 99) <= 15, job_id


def test_heavy_jobs_do_not_run_on_a_plain_push(forge_ci: Dict[str, Any]) -> None:
    for job_id in HEAVY_JOBS:
        cond = forge_ci["jobs"][job_id]["if"]
        assert "github.event_name == 'schedule'" in cond and "github.event_name == 'workflow_dispatch'" in cond, job_id
        assert "[ci full]" in cond, job_id
    for job_id in PUSH_JOBS:
        assert "schedule" not in forge_ci["jobs"][job_id].get("if", ""), job_id


def test_push_path_has_no_image_build_model_download_or_coverage(forge_ci: Dict[str, Any]) -> None:
    for job_id in PUSH_JOBS:
        script = _job_script(forge_ci["jobs"][job_id])
        for word in ("docker ", "buildx", "fetch_docling_models", "--cov", "playwright install"):
            assert word not in script, f"{job_id} runs {word!r} on the push path"


def test_unit_suite_is_sharded_so_every_test_runs_once(forge_ci: Dict[str, Any]) -> None:
    job = forge_ci["jobs"]["python-baseline-suite"]
    assert job["strategy"]["matrix"]["shard"] == [1, 2, 3] and job["strategy"]["fail-fast"] is False
    run = next(s for s in job["steps"] if s.get("name", "").startswith("Unit tests, shard"))
    assert run["env"] == {"SHARD": "${{ matrix.shard }}/3"} and 'F2W_SHARD="$SHARD"' in run["run"]



def test_build_app_does_not_build_images_for_forge_merge_pushes(build: Dict[str, Any]) -> None:
    on = triggers(build)
    assert "forge_merge" not in str(on["push"]) + str(on["pull_request"])
    assert "workflow_dispatch" in on, "forge_merge candidates are built by dispatching this workflow"
