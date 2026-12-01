#!/usr/bin/env python3
"""Name an already published commit as a release: ``vX.Y.Z-<variant>`` tags on the registry, no build (T24D, D2.5).

The tag path of ``.github/workflows/publish-image.yml``. Images are built and pushed only by the push to ``main`` that
contains a commit (``publish_candidate.py``); a release tag names those bytes. For each variant the commit's immutable
index ``sha-<commit>-<variant>`` and its per-platform tags must exist and agree, then ``vX.Y.Z-<variant>`` is created as a
registry-side re-tag of the index digest. A re-run is idempotent: a release tag that already resolves to that digest is
accepted, one that resolves elsewhere refuses (release tags are never moved). A commit that was never published refuses
with the fix spelled out. Only ``docker buildx imagetools`` is used, never ``docker build`` or ``docker push``.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, Optional, Sequence

sys.path.insert(0, str(Path(__file__).resolve().parent))
import publish_candidate as pc  # noqa: E402
import release_manifest as rm  # noqa: E402

PLATFORMS = ("linux/amd64", "linux/arm64")
COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")


class ReleaseRefused(Exception):
    """The release tag cannot be created as asked."""


def release(pub: pc.Publisher, *, commit: str, semver: str, run_url: str, actor: str) -> Dict[str, Any]:
    if not COMMIT_RE.match(commit):
        raise ReleaseRefused(f"not a full commit id: {commit!r}")
    if not pc.SEMVER_RE.match(semver):
        raise ReleaseRefused(f"not a release tag: {semver!r}")
    variants: Dict[str, Any] = {}
    for variant in rm.VARIANTS:
        immutable = f"{pub.repository}:sha-{commit}-{variant}"
        index = pub.digest(immutable)
        if not index:
            raise ReleaseRefused(
                f"{immutable} is not in the registry: commit {commit} was never published. Images are built and "
                "published only by the push to main that contains the commit. Merge it, let that publish run finish "
                "green, then create the release on that merge commit.")
        per_platform: Dict[str, str] = {}
        for platform in PLATFORMS:
            digest = pub.digest(f"{immutable}-{platform.split('/', 1)[1]}")
            if not digest:
                raise ReleaseRefused(f"{immutable}-{platform.split('/', 1)[1]} is missing: the publication of {commit} "
                                     "is incomplete; re-run its publish run before tagging")
            per_platform[platform] = digest
        if pub.children(immutable) != per_platform:
            raise ReleaseRefused(f"{immutable} does not list exactly its per-platform images {sorted(per_platform.values())}")
        release_ref = f"{pub.repository}:{semver}-{variant}"
        current = pub.digest(release_ref)
        created = False
        if current is None:
            pub._ok(["docker", "buildx", "imagetools", "create", "--tag", release_ref, f"{pub.repository}@{index}"])
            current = pub.digest(release_ref)
            created = True
        if current != index:
            raise ReleaseRefused(f"{release_ref} resolves to {current!r}, not {index}: release tags are never moved")
        variants[variant] = {"tag": release_ref, "digest": index, "platform_digests": per_platform, "created": created}
        platforms = ", ".join(f"{p.split('/', 1)[1]} {d}" for p, d in sorted(per_platform.items()))
        print(f"{'created' if created else 'already there'}: {release_ref} -> {index} ({platforms})")
    return {"schema": "f2w.release-tags/v1", "repository": pub.repository, "commit": commit, "semver": semver,
            "variants": variants, "run_url": run_url, "actor": actor}


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repository", required=True)
    parser.add_argument("--commit", required=True, help="the commit the release tag points at (40 hex)")
    parser.add_argument("--semver", required=True, help="the release tag, vMAJOR.MINOR.PATCH")
    parser.add_argument("--run-url", default="")
    parser.add_argument("--actor", default="")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        record = release(pc.Publisher(args.repository), commit=args.commit, semver=args.semver,
                         run_url=args.run_url, actor=args.actor)
    except (ReleaseRefused, pc.PublishRefused) as exc:
        print(f"release tag refused: {exc}", file=sys.stderr)
        return 1
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"release tags written: {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
