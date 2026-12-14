"""``f2w-fetch-kg``: download the bundled JSON knowledge graphs of one F2W release (forge embedding task F3).

The wheel never ships ``storage/kg`` (about 270 MB). An installed F2W that should answer from those graphs
(``make_client(graph_source="json", graph_paths=[...])``) fetches them once with this command. The command lists
``storage/kg/*.json`` at the release tag through the GitHub trees API and downloads each chosen file from
``raw.githubusercontent.com``. Each file must match its git blob id at that tag (the SHA-1 of ``blob <size>``, a NUL
byte and the bytes), or it is deleted and the command fails. Only the standard library is used. Nothing runs at import; files are written
only under ``--dest``.

Examples::

    f2w-fetch-kg --list
    f2w-fetch-kg --dest ~/.local/share/f2w/kg                  # the default graph (matkg_rsoxs_v4.json)
    f2w-fetch-kg --dest ./kg matkg_rsoxs_v4.json matkg_xray_papers_cborg_chat.json
    f2w-fetch-kg --dest ./kg --all                             # every top-level graph (~270 MB)
"""
from __future__ import annotations

import argparse
from collections.abc import Callable, Sequence
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import sys
from typing import IO
import urllib.request

REPOSITORY = "fair2wise/FAIR2WISE"
#: The graph fetched when no name is given: the current RSoXS knowledge graph.
DEFAULT_GRAPHS = ("matkg_rsoxs_v4.json",)
KG_PREFIX = "storage/kg/"
_TIMEOUT_S = 60.0
_CHUNK = 1 << 20

Opener = Callable[[str], IO[bytes]]


class FetchError(RuntimeError):
    """A graph could not be listed, downloaded or verified."""


@dataclass(frozen=True)
class RemoteGraph:
    """One ``storage/kg/<name>.json`` blob at a release tag.

    Attributes:
        name: File name (``matkg_rsoxs_v4.json``).
        size: Size in bytes.
        blob_sha: Git blob id at the tag.
    """

    name: str
    size: int
    blob_sha: str


def default_ref() -> str:
    """The tag of the installed release (``v<version>``), or ``main`` when the version is unknown."""
    from importlib.metadata import PackageNotFoundError, version

    try:
        return f"v{version('fair2wise')}"
    except PackageNotFoundError:
        return "main"


def _open(url: str) -> IO[bytes]:
    request = urllib.request.Request(url, headers={"User-Agent": "fair2wise-fetch-kg",  # noqa: S310 - fixed https hosts
                                                   "Accept": "application/vnd.github+json"})
    return urllib.request.urlopen(request, timeout=_TIMEOUT_S)  # type: ignore[no-any-return]  # noqa: S310


def list_graphs(ref: str, *, opener: Opener = _open) -> list[RemoteGraph]:
    """The top-level ``storage/kg/*.json`` graphs at ``ref``, by name.

    Raises:
        FetchError: The tree could not be read.
    """
    url = f"https://api.github.com/repos/{REPOSITORY}/git/trees/{ref}?recursive=1"
    try:
        with opener(url) as response:
            body = json.load(response)
    except Exception as exc:  # noqa: BLE001 - any transport/parse failure is one FetchError
        raise FetchError(f"could not list {KG_PREFIX} at {ref}: {exc}") from exc
    graphs = []
    for entry in body.get("tree", []):
        path = str(entry.get("path", ""))
        rest = path[len(KG_PREFIX):] if path.startswith(KG_PREFIX) else ""
        if entry.get("type") == "blob" and rest.endswith(".json") and "/" not in rest:
            graphs.append(RemoteGraph(rest, int(entry.get("size", 0)), str(entry["sha"])))
    return sorted(graphs, key=lambda g: g.name)


def fetch_graphs(dest: Path, names: Sequence[str], *, ref: str, opener: Opener = _open,
                 progress: Callable[[str], None] | None = None) -> list[Path]:
    """Download ``names`` from ``ref`` into ``dest`` and verify each against its git blob id.

    A file already present with the right blob id is kept and not downloaded again.

    Returns:
        The local paths, in the order of ``names``; pass them as ``make_client(graph_paths=...)``.

    Raises:
        FetchError: A name is not a graph at ``ref``, or a download failed or did not verify.
    """
    available = {g.name: g for g in list_graphs(ref, opener=opener)}
    missing = [n for n in names if n not in available]
    if missing:
        raise FetchError(f"not a graph in {KG_PREFIX} at {ref}: {', '.join(missing)} (see --list)")
    dest.mkdir(parents=True, exist_ok=True)
    paths = []
    for name in names:
        graph = available[name]
        target = dest / name
        if target.is_file() and _blob_sha(target) == graph.blob_sha:
            paths.append(target)
            continue
        url = f"https://raw.githubusercontent.com/{REPOSITORY}/{ref}/{KG_PREFIX}{name}"
        partial = target.with_name(target.name + ".part")
        if progress is not None:
            progress(f"fetching {name} ({graph.size / 1e6:.1f} MB)")
        try:
            with opener(url) as response, partial.open("wb") as out:
                while chunk := response.read(_CHUNK):
                    out.write(chunk)
        except Exception as exc:  # noqa: BLE001 - any transport failure is one FetchError
            partial.unlink(missing_ok=True)
            raise FetchError(f"could not download {name} from {ref}: {exc}") from exc
        if _blob_sha(partial) != graph.blob_sha:
            partial.unlink(missing_ok=True)
            raise FetchError(f"{name} does not match its git blob id at {ref}; nothing was kept")
        partial.replace(target)
        paths.append(target)
    return paths


def _blob_sha(path: Path) -> str:
    digest = hashlib.sha1(usedforsecurity=False)
    digest.update(b"blob %d\0" % path.stat().st_size)
    with path.open("rb") as handle:
        while chunk := handle.read(_CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="f2w-fetch-kg", description=__doc__.split("\n\n")[0] if __doc__ else None)
    p.add_argument("names", nargs="*", help=f"graph file names (default: {', '.join(DEFAULT_GRAPHS)})")
    p.add_argument("--dest", type=Path, default=Path("storage/kg"), help="target directory (default: ./storage/kg)")
    p.add_argument("--ref", default=None, help="git tag or branch (default: the installed release tag)")
    p.add_argument("--all", action="store_true", help="every top-level graph (~270 MB)")
    p.add_argument("--list", action="store_true", help="list the graphs at --ref and exit")
    return p


def _say(line: str) -> None:
    sys.stderr.write(line + "\n")


def main(argv: Sequence[str] | None = None) -> int:
    """Console entry point; prints one local path per fetched graph on stdout."""
    args = _parser().parse_args(argv)
    ref = args.ref or default_ref()
    try:
        if args.list:
            for graph in list_graphs(ref):
                sys.stdout.write(f"{graph.name}\t{graph.size}\n")
            return 0
        names = [g.name for g in list_graphs(ref)] if args.all else (args.names or list(DEFAULT_GRAPHS))
        paths = fetch_graphs(args.dest.expanduser(), names, ref=ref, progress=_say)
    except FetchError as exc:
        sys.stderr.write(f"f2w-fetch-kg: {exc}\n")
        return 1
    for path in paths:
        sys.stdout.write(f"{path}\n")
    return 0


if __name__ == "__main__":  # pragma: no cover - console script
    raise SystemExit(main())
