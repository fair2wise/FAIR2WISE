"""Resource-root discovery for schemas, vocabularies and ``config.yml`` (T04).

Schema/vocabulary assets (``storage/schema/**``), ``config.yml`` and the
data trees under ``storage/`` live outside the ``app/`` package. The source tree
keeps one copy of the owner-governed schemas (T22A/H3); the wheel build
(``setup.py``, forge task F3) copies ``config.yml`` and ``storage/schema`` into
``f2w/_resources``, byte for byte. The graphs (``storage/kg``) and corpora
(``storage/terminology``) are never packaged. Resources resolve from one root:

1. ``F2W_RESOURCE_ROOT`` when set (an operator-chosen tree, for example one
   holding ``storage/kg`` as well);
2. otherwise, in a checkout (``app/`` tree, including an editable install),
   the repository root, i.e. exactly the paths used before T04;
3. otherwise, in an installed wheel, the packaged ``f2w/_resources`` tree
   (read through ``importlib.resources``; schemas and ``config.yml`` only);
4. otherwise ``None``: config lookups fall back to their defaults, and
   resolving a missing asset raises :class:`ResourceRootError` naming the variable.

The root is read at call time, never at import.
"""
from __future__ import annotations

from importlib import resources as _importlib_resources
import os
from pathlib import Path

RESOURCE_ROOT_VAR = "F2W_RESOURCE_ROOT"
_PACKAGE_DIR = Path(__file__).resolve().parents[1]  # app/ in a checkout, site-packages/f2w when installed


class ResourceRootError(FileNotFoundError):
    """A resource is needed but no resource root is configured (installed wheel)."""


def is_checkout() -> bool:
    """True when this code runs from the ``app/`` source tree rather than an installed ``f2w`` wheel."""
    return _PACKAGE_DIR.name == "app"


def packaged_resource_root() -> Path | None:
    """The ``_resources`` tree shipped inside an installed wheel, or ``None`` (checkouts have none)."""
    package = __name__.split(".", 1)[0]  # ``f2w`` when installed, ``app`` in a checkout
    try:
        candidate = _importlib_resources.files(package).joinpath("_resources")
    except (ModuleNotFoundError, TypeError):  # not importable as a package (should not happen)
        return None
    if not candidate.is_dir():
        return None
    return Path(str(candidate))


def resource_root() -> Path | None:
    """Return the configured resource root, the checkout root, the packaged resources, or ``None``."""
    explicit = os.environ.get(RESOURCE_ROOT_VAR, "").strip()
    if explicit:
        return Path(explicit).expanduser().resolve()
    if is_checkout():
        return _PACKAGE_DIR.parent
    return packaged_resource_root()


def resolve_resource(path: str | Path) -> Path:
    """Resolve a schema/vocabulary path without depending on the working directory.

    Absolute paths and relative paths that exist from the current directory are
    returned unchanged (explicit CLI arguments keep their meaning). Any other
    relative path, such as the built-in ``storage/schema/...`` defaults, is
    resolved against :func:`resource_root`.
    """
    candidate = Path(path).expanduser()
    if candidate.is_absolute() or candidate.exists():
        return candidate
    root = resource_root()
    if root is None:
        raise ResourceRootError(
            f"{path!s} not found and no resource root is configured; set {RESOURCE_ROOT_VAR} "
            "to the directory that contains storage/ and config.yml"
        )
    return root / candidate
