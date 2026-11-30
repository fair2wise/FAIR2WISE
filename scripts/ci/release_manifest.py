#!/usr/bin/env python3
"""Release manifest for the three FAIR2WISE image variants (T24D).

``build`` (``.github/workflows/build-app.yml``) writes ``release-manifest.json`` after the
three candidates of one commit were built and checked by ``scripts/ci/image_checks.py``:
the commit, the identity of each variant (image id, rootfs layer digests, platform, labels,
check results), the dependency lock hashes, the pinned Tiled wheel hash, the frozen UI tree,
the base images that were used with their resolved digests (owner decision O-O6 D2.9; since the
K3s pilot the Dockerfile pins them by digest itself and CI still records what it resolved), the
platform the manifest describes (``linux/amd64`` or ``linux/arm64``, one manifest per platform) and, when the
repository holds one, a reference to the newest binary evaluation report (O-O6 D2.10:
recorded for information, never gating). Nothing in it is a credential.

``verify`` (``.github/workflows/publish-image.yml``) refuses a manifest that is not a passed
candidate of the expected commit, or images whose identity differs from what was tested.

:func:`build_publication` (used by ``publish_candidate.py``) records what the publish job
pushed: per variant the registry manifest digest and the tags written, plus the manifest's
binary report reference. A report verdict never gates a build or a publication (owner
decisions H3 B and O-O6 D2.10).

``shipped_untracked_files`` (T28C, A5-1) lists files the Dockerfile ships from the build
context that are not in the commit's tree, so the images would depend on the builder's disk.
Since owner decision PC-1 (D3.1, O-D3, 2026-10-30: the terminology harvest files are tracked
and shipped) it is a refusal (:data:`REFUSE_SHIPPED_UNTRACKED_FILES`); before that it was a
``WARNING: `` entry in ``problems``.

Standard library only; never imports the application (no ``load_dotenv`` side effects).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

SCHEMA = "f2w.release-manifest/v1"
PUBLICATION_SCHEMA = "f2w.release-publication/v1"
VARIANTS = ("local", "als-dev", "als-prod", "als-hub-dev")
# One manifest is written per platform (each built and checked on a native runner); publication
# joins them in a multi-arch index.
PLATFORMS = ("linux/amd64", "linux/arm64")
TILED_MODE = {"local": "managed", "als-dev": "external", "als-prod": "external", "als-hub-dev": "external"}
TILED_URL = {"local": None, "als-dev": "https://tiled-staging.als.lbl.gov", "als-prod": "https://tiled.als.lbl.gov",
             "als-hub-dev": None}
REQUIRED_RUNTIME_ENV = {"local": [], "als-dev": ["F2W_CORS_ORIGINS"], "als-prod": ["F2W_CORS_ORIGINS"],
                        "als-hub-dev": ["F2W_TILED_URL"]}
REQUIRED_MOUNTS = {
    "local": ["/var/lib/fair2wise/state", "/var/lib/fair2wise/tiled"],
    "als-dev": ["/var/lib/fair2wise/state"],
    "als-prod": ["/var/lib/fair2wise/state"],
    "als-hub-dev": ["/var/lib/fair2wise/state"],
}
BASE_PATH = "/fair2wise"
GATEWAY_PORT = 8080

# Files whose bytes decide what goes into the three images.
LOCK_FILES = (
    "pixi.toml",
    "pixi.lock",
    "ui/package-lock.json",
    "docker/profiles/local.json",
    "docker/profiles/als-dev.json",
    "docker/profiles/als-prod.json",
    "docker/profiles/als-hub-dev.json",
    "Dockerfile",
    ".dockerignore",
)
FROZEN_UI_SOURCE = ".github/workflows/forge-merge-ci.yml"
TILED_CONFIG = "app/modules/deployment/tiled_config.py"
COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
# Where the binary evaluation reports live (H3 B); the newest committed one is referenced.
BINARY_REPORT_GLOB = "docs/migration/reviews/**/binary_report*.json"

# Problems that start with this prefix are recorded but do not stop a candidate (T28C).
WARNING_PREFIX = "WARNING: "
# A5-1 / PC-1 (owner decision pending): files the Dockerfile COPY lines ship from the build
# context that are not tracked at the commit make the image depend on the builder's disk.
# Owner decision PC-1 (D3.1, O-D3, 2026-10-30) tracked the storage/terminology/*.json harvest
# files and made this a refusal: ``verify`` refuses the candidate like any other problem.
# (Pass ``refuse_shipped_untracked=False`` to ``build_manifest`` to get the pre-PC-1 warning.)
REFUSE_SHIPPED_UNTRACKED_FILES = True


class ManifestError(Exception):
    """The manifest or the images do not satisfy the release contract."""


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def git(root: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, check=True).stdout.strip()


def frozen_ui_pin(root: Path) -> str:
    """The ``FROZEN_UI_TREE`` pin from the migration CI workflow (single source of truth)."""
    text = (root / FROZEN_UI_SOURCE).read_text(encoding="utf-8")
    match = re.search(r"^\s*FROZEN_UI_TREE:\s*([0-9a-f]{40})\s*$", text, re.MULTILINE)
    if not match:
        raise ManifestError(f"FROZEN_UI_TREE not found in {FROZEN_UI_SOURCE}")
    return match.group(1)


def tiled_pins(root: Path) -> Dict[str, Any]:
    """Tiled version and wheel hash from tiled_config.py, cross-checked against the Dockerfile."""
    text = (root / TILED_CONFIG).read_text(encoding="utf-8")
    pins = {}
    for name in ("PINNED_TILED_VERSION", "PINNED_TILED_WHEEL", "PINNED_TILED_WHEEL_SHA256"):
        match = re.search(rf'^{name}\s*=\s*"([^"]+)"', text, re.MULTILINE)
        if not match:
            raise ManifestError(f"{name} not found in {TILED_CONFIG}")
        pins[name] = match.group(1)
    dockerfile = (root / "Dockerfile").read_text(encoding="utf-8")
    lock = (root / "pixi.lock").read_text(encoding="utf-8")
    # The image installs the Tiled environment with --locked, and pixi.lock records the owner-pinned
    # wheel's sha256 (pixi refuses any other bytes for that artifact).
    entry = re.search(rf"^- pypi: \S*{re.escape(pins['PINNED_TILED_WHEEL'])}\n(?:  .*\n)+", lock, re.MULTILINE)
    lock_records_hash = bool(entry) and f"sha256: {pins['PINNED_TILED_WHEEL_SHA256']}" in entry.group(0)
    locked_install = "pixi install --locked -e tiled-server" in dockerfile
    return {
        "version": pins["PINNED_TILED_VERSION"],
        "wheel": pins["PINNED_TILED_WHEEL"],
        "wheel_sha256": pins["PINNED_TILED_WHEEL_SHA256"],
        "lock_records_pinned_hash": lock_records_hash and locked_install,
        "bundled_in": ["local"],
    }


# ------------------------------------------------------------------ shipped files vs git ----
# A light reading of the Dockerfile and .dockerignore (the test-side model is
# tests/images/dockerfile_model.py; this script must not import test code).


def _dockerfile_lines(text: str) -> List[str]:
    """Logical instructions: comments dropped, ``\\`` continuations joined."""
    out: List[str] = []
    buffer = ""
    for raw in text.splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.endswith("\\"):
            buffer += stripped[:-1].rstrip() + " "
            continue
        out.append(buffer + stripped)
        buffer = ""
    return out


def context_copy_sources(dockerfile_text: str, targets: Sequence[str] = VARIANTS) -> List[str]:
    """Build-context paths that ``COPY``/``ADD`` lines place into ``targets`` (through their ``FROM`` lineage).

    ``COPY --from=<stage>`` lines are not context copies and are skipped. Sources are returned
    without a trailing slash, in Dockerfile order, deduplicated.
    """
    stages: Dict[str, Dict[str, Any]] = {}
    order: List[str] = []
    current: Optional[str] = None
    for line in _dockerfile_lines(dockerfile_text):
        keyword, _, args = line.partition(" ")
        keyword = keyword.upper()
        if keyword == "FROM":
            words = args.split()
            name = words[2] if len(words) >= 3 and words[1].upper() == "AS" else f"stage{len(order)}"
            stages[name] = {"base": words[0], "sources": []}
            order.append(name)
            current = name
        elif keyword in ("COPY", "ADD") and current is not None:
            words = [w for w in args.split() if w]
            if any(w.startswith("--from=") for w in words):
                continue
            plain = [w for w in words if not w.startswith("--")]
            stages[current]["sources"].extend(plain[:-1])
    found: List[str] = []
    for target in targets:
        name: Optional[str] = target
        while name in stages:
            for src in stages[name]["sources"]:
                src = src.rstrip("/")
                if src not in found:
                    found.append(src)
            name = stages[name]["base"]
    return found


def _ignore_regex(pattern: str) -> "re.Pattern[str]":
    out, i = "", 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out, i = out + "(?:.*/)?", i + 3
        elif pattern.startswith("**", i):
            out, i = out + ".*", i + 2
        elif pattern[i] == "*":
            out, i = out + "[^/]*", i + 1
        elif pattern[i] == "?":
            out, i = out + "[^/]", i + 1
        else:
            out, i = out + re.escape(pattern[i]), i + 1
    return re.compile(f"^{out}(?:/.*)?$")


def dockerignore_rules(text: str) -> List[Any]:
    rules = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        negate = line.startswith("!")
        if negate:
            line = line[1:].strip()
        rules.append((negate, _ignore_regex(line.lstrip("/").rstrip("/"))))
    return rules


def dockerignored(path: str, rules: Sequence[Any]) -> bool:
    result = False
    for negate, regex in rules:
        if regex.match(path):
            result = not negate
    return result


def shipped_untracked_files(root: Path, commit: str, *, dockerfile_text: Optional[str] = None,
                            dockerignore_text: Optional[str] = None) -> List[str]:
    """Files on disk under the Dockerfile's context COPY sources, not .dockerignored, not in ``commit``'s tree.

    These are what a build from this checkout puts into the images although a build from the
    commit alone cannot (A5-1). Paths are repository-relative, sorted. Only files under the COPY
    sources are considered, so a dirty tree elsewhere does not count.
    """
    if dockerfile_text is None:
        dockerfile_text = (root / "Dockerfile").read_text(encoding="utf-8")
    if dockerignore_text is None:
        ignore_path = root / ".dockerignore"
        dockerignore_text = ignore_path.read_text(encoding="utf-8") if ignore_path.exists() else ""
    rules = dockerignore_rules(dockerignore_text)
    sources = context_copy_sources(dockerfile_text)
    tracked = set(git(root, "ls-tree", "-r", "--name-only", "--full-tree", commit).splitlines())
    untracked: List[str] = []
    for src in sources:
        base = root / src
        if base.is_file():
            candidates = [src]
        elif base.is_dir():
            candidates = [p.relative_to(root).as_posix() for p in sorted(base.rglob("*")) if p.is_file()]
        else:
            continue
        for rel in candidates:
            if rel in tracked or dockerignored(rel, rules):
                continue
            untracked.append(rel)
    return sorted(set(untracked))


def is_warning(problem: str) -> bool:
    return problem.startswith(WARNING_PREFIX)


def refusals(problems: Sequence[str]) -> List[str]:
    """The problems that stop a candidate (everything that is not a WARNING)."""
    return [p for p in problems if not is_warning(p)]


def load_checks(paths: Sequence[Path]) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    for path in paths:
        data = json.loads(path.read_text(encoding="utf-8"))
        variant = data.get("variant")
        if variant not in VARIANTS:
            raise ManifestError(f"{path}: unknown variant {variant!r}")
        if variant in out:
            raise ManifestError(f"{path}: duplicate variant {variant}")
        out[variant] = data
    return out


def base_image_digests(base_images: Mapping[str, str]) -> Dict[str, Optional[str]]:
    """``{tag: sha256 digest}`` from the resolved ``NAME=REPO@sha256:...`` references (D2.9).

    A reference without a digest maps to ``None``; :func:`build_manifest` records that as a
    refusal, because an unresolved base image makes the build unreproducible.
    """
    out: Dict[str, Optional[str]] = {}
    for name, resolved in base_images.items():
        _, sep, digest = resolved.partition("@")
        out[name] = digest if sep and DIGEST_RE.match(digest) else None
    return out


def latest_binary_report(root: Path) -> Optional[str]:
    """Repository-relative path of the most recently committed binary evaluation report, if any (D2.10).

    Reports are matched by :data:`BINARY_REPORT_GLOB`; the newest commit date wins, then the
    path (so the choice is deterministic). Untracked files are never chosen.
    """
    candidates = sorted(p.relative_to(root).as_posix() for p in root.glob(BINARY_REPORT_GLOB) if p.is_file())
    newest: Optional[str] = None
    newest_time = -1
    for rel in candidates:
        stamp = git(root, "log", "-1", "--format=%ct", "--", rel)
        if not stamp:
            continue  # untracked or never committed
        when = int(stamp)
        if when > newest_time or (when == newest_time and newest is not None and rel > newest):
            newest, newest_time = rel, when
    return newest


def build_manifest(*, root: Path, commit: str, ref: str, event: str, repository: str, image_repository: str,
                   run_id: str, run_attempt: str, server_url: str, checks: Mapping[str, Mapping[str, Any]],
                   base_images: Mapping[str, str], binary_report: Optional[str] = None,
                   refuse_shipped_untracked: bool = REFUSE_SHIPPED_UNTRACKED_FILES,
                   platform: Optional[str] = None) -> Dict[str, Any]:
    """Assemble the manifest; ``candidate_ok`` says whether it may ever be published.

    ``problems`` holds refusals and, prefixed :data:`WARNING_PREFIX`, warnings that are recorded
    without stopping the candidate. Today's only warning is ``shipped_untracked_files`` (A5-1);
    ``refuse_shipped_untracked`` (PC-1) turns it into a refusal.

    ``base_images`` maps each tag the Dockerfile names to the reference CI resolved it to
    (``repo@sha256:...``); the digests are recorded separately (D2.9). ``binary_report`` is a
    repository-relative report path to reference, or ``None`` for none (D2.10); its verdict is
    recorded and never consulted. ``platform`` (``linux/arm64``) is the platform the images were built
    for; every variant's recorded platform must equal it, otherwise the candidate is refused.
    """
    if not COMMIT_RE.match(commit):
        raise ManifestError(f"commit must be a full 40-hex object id, got {commit!r}")
    problems: List[str] = []
    digests = base_image_digests(base_images)
    for name, digest in digests.items():
        if digest is None:
            problems.append(f"base image {name} was not resolved to a digest ({base_images[name]!r})")
    binary = binary_reference(root, binary_report) if binary_report else None
    untracked = shipped_untracked_files(root, commit)
    if untracked:
        text = (f"{len(untracked)} file(s) the Dockerfile ships from the build context are not tracked at "
                f"{commit[:12]} (image content depends on the builder's disk, A5-1): "
                + ", ".join(untracked[:5]) + (" ..." if len(untracked) > 5 else ""))
        problems.append(text if refuse_shipped_untracked else WARNING_PREFIX + text)
    pinned_ui = frozen_ui_pin(root)
    actual_ui = git(root, "rev-parse", f"{commit}:ui")
    if actual_ui != pinned_ui:
        problems.append(f"ui tree {actual_ui} differs from FROZEN_UI_TREE {pinned_ui}")
    tiled = tiled_pins(root)
    if not tiled["lock_records_pinned_hash"]:
        problems.append("pixi.lock does not record the pinned Tiled wheel sha256, or the Dockerfile does not install it --locked")
    variants: Dict[str, Any] = {}
    for variant in VARIANTS:
        report = checks.get(variant)
        if report is None:
            problems.append(f"variant {variant} missing")
            continue
        identity = report.get("identity") or {}
        labels = identity.get("labels") or {}
        if not report.get("passed"):
            failed = [c["name"] for c in report.get("checks", []) if not c.get("ok")]
            problems.append(f"{variant}: checks failed: {', '.join(failed) or 'none recorded'}")
        if labels.get("org.opencontainers.image.revision") != commit:
            problems.append(f"{variant}: image revision label is not {commit}")
        if platform and identity.get("platform") != platform:
            problems.append(f"{variant}: image platform {identity.get('platform')!r} is not {platform}")
        variants[variant] = {
            "docker_target": variant,
            "image_id": identity.get("image_id"),
            "rootfs_layers": identity.get("rootfs_layers") or [],
            "platform": identity.get("platform"),
            "size": identity.get("size"),
            "labels": labels,
            "base_path": BASE_PATH,
            "gateway_port": GATEWAY_PORT,
            "tiled_mode": TILED_MODE[variant],
            "tiled_url": TILED_URL[variant],
            "bundles_tiled_server": variant == "local",
            "required_runtime_env": REQUIRED_RUNTIME_ENV[variant],
            "required_mounts": REQUIRED_MOUNTS[variant],
            "checks": report.get("checks", []),
            "checks_passed": bool(report.get("passed")),
        }
    platforms = sorted({v["platform"] for v in variants.values() if v.get("platform")})
    if platform is None and len(platforms) == 1:
        platform = platforms[0]
    return {
        "schema": SCHEMA,
        "repository": repository,
        "image_repository": image_repository,
        "commit": commit,
        "ref": ref,
        "event": event,
        "workflow_run": {
            "id": run_id,
            "attempt": run_attempt,
            "url": f"{server_url}/{repository}/actions/runs/{run_id}" if run_id else None,
        },
        "frozen_ui_tree": {"pinned": pinned_ui, "actual": actual_ui, "matches": actual_ui == pinned_ui},
        "locks": {name: sha256_file(root / name) for name in LOCK_FILES if (root / name).exists()},
        "shipped_untracked_files": untracked,
        "tiled": tiled,
        "base_images": dict(sorted(base_images.items())),
        "base_image_digests": dict(sorted(digests.items())),
        "platform": platform,
        "platforms_tested": platforms,
        "variants": variants,
        "binary_report": binary,
        "data_release": None,
        "notes": [
            "Image identity only. Graph snapshots and their binary reports are released separately (D31, T26B).",
            "No corpus, credential or Tiled catalog is part of any variant (checked per variant above).",
        ],
        "candidate_ok": not refusals(problems),
        "problems": problems,
    }


def verify_manifest(manifest: Mapping[str, Any], *, commit: str, platform: Optional[str] = None) -> None:
    """Refuse anything but a passed three-variant candidate of ``commit`` (for ``platform``, when given)."""
    if manifest.get("schema") != SCHEMA:
        raise ManifestError(f"unexpected schema {manifest.get('schema')!r}")
    if manifest.get("commit") != commit:
        raise ManifestError(f"manifest commit {manifest.get('commit')!r} is not {commit!r}")
    if platform is not None and manifest.get("platform") != platform:
        raise ManifestError(f"manifest platform {manifest.get('platform')!r} is not {platform!r}")
    if manifest.get("event") == "pull_request":
        raise ManifestError("a pull_request candidate is never published")
    if not manifest.get("candidate_ok") or refusals(list(manifest.get("problems") or [])):
        raise ManifestError(f"candidate did not pass: {manifest.get('problems')}")
    if not (manifest.get("frozen_ui_tree") or {}).get("matches"):
        raise ManifestError("ui tree does not match FROZEN_UI_TREE")
    variants = manifest.get("variants") or {}
    if sorted(variants) != sorted(VARIANTS):
        raise ManifestError(f"variants {sorted(variants)} are not {sorted(VARIANTS)}")
    if len({entry.get("image_id") for entry in variants.values()}) != len(VARIANTS):
        raise ManifestError("the three variants must be three different images")
    for name, entry in variants.items():
        if not entry.get("checks_passed"):
            raise ManifestError(f"{name}: checks did not pass")
        if not DIGEST_RE.match(str(entry.get("image_id"))):
            raise ManifestError(f"{name}: image_id {entry.get('image_id')!r} is not a sha256 digest")
        if not entry.get("rootfs_layers"):
            raise ManifestError(f"{name}: no rootfs layers recorded")


def verify_images(manifest: Mapping[str, Any], inspected: Sequence[Mapping[str, Any]],
                  refs: Mapping[str, str], commit: Optional[str] = None) -> None:
    """The loaded images (``docker image inspect`` output) are the tested ones.

    Each variant is found by its local tag and must have the recorded rootfs layers (the filesystem bytes), the
    recorded labels (profile, revision and the rest the build saw) and, when ``commit`` is given, that revision. The
    daemon's image id is reported but not required: the v0.1.1 run refused the arm64 ``als-dev`` image because the
    amd64 runner's daemon gave a loaded image an id other than the one the arm64 build runner recorded, with the
    layers and labels unchanged. The archive's sha256 is checked before the load, and the publish and promotion
    scripts compare layers and labels, never ids.
    """
    for variant, entry in (manifest.get("variants") or {}).items():
        ref = refs.get(variant)
        if not ref:
            raise ManifestError(f"{variant}: no local tag given to verify")
        items = [item for item in inspected if ref in (item.get("RepoTags") or [])]
        if len(items) != 1:
            raise ManifestError(f"{variant}: {len(items)} loaded images are tagged {ref}, expected exactly one")
        item = items[0]
        layers = list((item.get("RootFS") or {}).get("Layers") or [])
        if layers != entry["rootfs_layers"]:
            raise ManifestError(f"{variant}: rootfs layers differ from the tested image")
        labels = (item.get("Config") or {}).get("Labels") or {}
        if labels.get("f2w.profile") != variant:
            raise ManifestError(f"{variant}: loaded image has profile label {labels.get('f2w.profile')!r}")
        if commit is not None and labels.get("org.opencontainers.image.revision") != commit:
            raise ManifestError(f"{variant}: loaded image has revision label "
                                f"{labels.get('org.opencontainers.image.revision')!r}, not {commit}")
        recorded = entry.get("labels") or {}
        if recorded and dict(labels) != dict(recorded):
            raise ManifestError(f"{variant}: loaded image labels differ from the tested image")
        if item.get("Id") != entry["image_id"]:
            print(f"release manifest: warning: {variant}: the daemon reports image id {item.get('Id')} for {ref}; the "
                  f"build recorded {entry['image_id']} (same layers and labels; the id form depends on the daemon's "
                  "image store)", file=sys.stderr)


def binary_reference(root: Path, rel_path: str) -> Dict[str, Any]:
    """Information-only reference to a binary evaluation report (never a gate)."""
    path = (root / rel_path).resolve()
    if root.resolve() not in path.parents:
        raise ManifestError("binary report must be inside the repository")
    raw = path.read_bytes()
    try:
        report = json.loads(raw)
    except ValueError:
        report = {}
    gate = report.get("gate") if isinstance(report.get("gate"), Mapping) else {}
    return {
        "path": rel_path,
        "sha256": hashlib.sha256(raw).hexdigest(),
        "report_kind": report.get("report_kind"),
        "verdict": gate.get("status"),
        "provisional": gate.get("provisional"),
        "gating": False,
    }


def build_publication(manifest: Mapping[str, Any], *, digests: Mapping[str, str], tags: Mapping[str, List[str]],
                      run_url: str, actor: str, binary: Optional[Mapping[str, Any]] = None,
                      platform_digests: Optional[Mapping[str, Mapping[str, str]]] = None,
                      manifests: Optional[Mapping[str, Mapping[str, Any]]] = None) -> Dict[str, Any]:
    """The publication record; ``binary`` defaults to the manifest's own report reference (D2.10).

    Multi-arch: ``digests`` are the index digests, ``platform_digests`` maps variant -> platform -> digest of
    the per-platform image, and ``manifests`` (platform -> manifest) records every platform's manifest.
    """
    if binary is None:
        binary = manifest.get("binary_report")
    for variant in VARIANTS:
        if not DIGEST_RE.match(str(digests.get(variant))):
            raise ManifestError(f"{variant}: published digest {digests.get(variant)!r} is not a sha256 digest")
    record = {
        "schema": PUBLICATION_SCHEMA,
        "manifest_commit": manifest["commit"],
        "image_repository": manifest["image_repository"],
        "build_run": manifest["workflow_run"],
        "publish_run_url": run_url,
        "actor": actor,
        "variants": {
            v: {
                "image_id": manifest["variants"][v]["image_id"],
                "digest": digests[v],
                "reference": f"{manifest['image_repository']}@{digests[v]}",
                "tags": tags.get(v, []),
                **({"platforms": {
                    plat: {"digest": dg, "reference": f"{manifest['image_repository']}@{dg}",
                           "image_id": (manifests or {}).get(plat, {}).get("variants", {}).get(v, {}).get("image_id")}
                    for plat, dg in platform_digests[v].items()}} if platform_digests else {}),
            }
            for v in VARIANTS
        },
        "binary_report": binary,
        "manifest": manifest,
    }
    if manifests:
        record["manifests"] = dict(manifests)
    return record


def _pairs(values: Sequence[str]) -> Dict[str, str]:
    out = {}
    for value in values:
        key, sep, val = value.partition("=")
        if not sep:
            raise ManifestError(f"expected NAME=VALUE, got {value!r}")
        out[key] = val
    return out


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)

    b = sub.add_parser("build")
    b.add_argument("--root", type=Path, default=Path("."))
    b.add_argument("--commit", required=True)
    b.add_argument("--ref", required=True)
    b.add_argument("--event", required=True)
    b.add_argument("--repository", required=True)
    b.add_argument("--image-repository", required=True)
    b.add_argument("--run-id", default="")
    b.add_argument("--run-attempt", default="")
    b.add_argument("--server-url", default="https://github.com")
    b.add_argument("--checks", type=Path, nargs="+", required=True)
    b.add_argument("--base-image", action="append", default=[], help="NAME=RESOLVED_REFERENCE (repo@sha256:...)")
    b.add_argument("--binary-report", default="latest",
                   help="repository path of a binary evaluation report to reference, 'latest' (default: the "
                        "newest committed report under docs/migration/reviews) or 'none'; information only")
    b.add_argument("--platform", choices=PLATFORMS, default=None,
                   help="platform the images were built for; every variant must report it")
    b.add_argument("--out", type=Path, required=True)

    v = sub.add_parser("verify")
    v.add_argument("--manifest", type=Path, required=True)
    v.add_argument("--commit", required=True)
    v.add_argument("--platform", choices=PLATFORMS, default=None, help="refuse a manifest of another platform")
    v.add_argument("--inspect", type=Path, help="docker image inspect JSON of the loaded images")
    v.add_argument("--ref", action="append", default=[], help="VARIANT=LOCAL_TAG")

    args = parser.parse_args(argv)
    try:
        if args.command == "build":
            if args.binary_report == "latest":
                binary_report = latest_binary_report(args.root)
            elif args.binary_report in ("", "none"):
                binary_report = None
            else:
                binary_report = args.binary_report
            manifest = build_manifest(
                root=args.root, commit=args.commit, ref=args.ref, event=args.event, repository=args.repository,
                image_repository=args.image_repository, run_id=args.run_id, run_attempt=args.run_attempt,
                server_url=args.server_url, checks=load_checks(args.checks), base_images=_pairs(args.base_image),
                binary_report=binary_report, platform=args.platform)
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            for problem in manifest["problems"]:
                print(f"release manifest: {problem}", file=sys.stderr)
            if manifest["shipped_untracked_files"]:
                print(f"release manifest: shipped_untracked_files={len(manifest['shipped_untracked_files'])} "
                      "(see the manifest; PC-1 decides whether this refuses a candidate)", file=sys.stderr)
            return 0 if manifest["candidate_ok"] else 1
        if args.command == "verify":
            manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
            verify_manifest(manifest, commit=args.commit, platform=args.platform)
            if args.inspect:
                verify_images(manifest, json.loads(args.inspect.read_text(encoding="utf-8")), _pairs(args.ref),
                              commit=args.commit)
            print(f"release manifest ok: {args.commit}")
            return 0
        raise ManifestError(f"unknown command {args.command}")
    except (ManifestError, OSError, ValueError, subprocess.CalledProcessError) as exc:
        print(f"release manifest refused: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
