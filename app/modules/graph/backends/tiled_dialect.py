"""Tiled graph GraphQL dialects: the write-path differences between Tiled 0.2.18 and 0.2.21.

Only the importer's writes and the link reads it makes depend on the dialect; every caller keeps passing the opaque
``access`` mapping (``{}`` or ``{"tags": [...]}``) and this module turns it into what the server accepts:

* 0.2.18: ``accessBlob`` (a JSON object) on links and on every create; ``updateEntity``/``updateLink`` fail unless
  ``accessBlob`` is sent, so every update carries it.
* 0.2.21: ``accessTags`` (a list of tag names) on links, entities and their create inputs. No tags means the node is
  tagged with the writer's own principal tag (private to it). An update changes only the fields it names, so it sends
  no access field. A tag must be defined and owned by the writer, or the server rejects the write (see
  :data:`POLICY_REJECTION`).

``deleteEntity`` cascades into every link on the entity, whoever owns it (both versions). On 0.2.21 a link whose
tags the writer cannot read (for example another principal's private ``user:`` link) is not returned by the writer's
pre-delete scan, so the "refuse when a foreign link exists" rule cannot see it and the cascade would delete it
silently. The 0.2.21 dialect therefore refuses ``delete_entity`` (``cascade_is_blind``); records are retired by type instead.

The dialect is chosen by the trusted startup setting ``F2W_TILED_EXPECTED_VERSION`` (default: the pinned 0.2.18); a version
without a dialect is refused. ``nodeId``/``isNodeBound`` appear only in the capability probes and the lookup read,
which already falls back, so they are not part of the write path.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import re
from typing import Any

from ..ports import ContractError, ErrorCode

#: Prefix of the GraphQL error the 0.2.21 access policy raises for a tag it refuses (undefined, not owned, ``public``).
POLICY_REJECTION = "Access policy rejects"
#: A tag name F2W will send. ``user:`` and ``service:`` tags are the server's own and can never be applied by hand.
TAG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")
_FORBIDDEN_PREFIXES = ("user:", "service:")


def validate_tags(tags: object) -> list[str]:
    """Return ``tags`` as a list of acceptable tag names, or raise ``INVALID_INPUT``."""
    if not isinstance(tags, (list, tuple)) or not all(isinstance(t, str) for t in tags):
        raise ContractError(ErrorCode.INVALID_INPUT, "access tags must be a list of strings")
    out = [t.strip() for t in tags]
    for tag in out:
        if not TAG_RE.match(tag) or tag.casefold().startswith(_FORBIDDEN_PREFIXES) or tag.casefold() == "public":
            raise ContractError(ErrorCode.INVALID_INPUT, f"access tag {tag!r} cannot be applied by F2W")
    return out


@dataclass(frozen=True)
class GraphDialect:
    """The GraphQL shape of one Tiled version's graph writes.

    Attributes:
        version: The ``library_version`` this dialect is for.
        tags_native: ``True`` for ``accessTags`` (0.2.21), ``False`` for ``accessBlob`` (0.2.18).
        cascade_is_blind: See the module docstring.
    """

    version: str
    tags_native: bool

    @property
    def cascade_is_blind(self) -> bool:
        """True when ``deleteEntity`` can delete links the writer's own scan cannot see (tag visibility, 0.2.21)."""
        return self.tags_native

    @property
    def link_fields(self) -> str:
        """The selection of a link row, including its access field."""
        return "id predicate subjectId objectId properties " + ("accessTags" if self.tags_native else "accessBlob")

    def access_input(self, access: Mapping[str, Any]) -> dict[str, Any]:
        """The access field of a create input for ``access`` (``{}`` or ``{"tags": [...]}``)."""
        if not self.tags_native:
            return {"accessBlob": dict(access)}
        extra = set(access) - {"tags"}
        if extra:
            raise ContractError(ErrorCode.INVALID_INPUT,
                                f"Tiled {self.version} carries access tags only; unsupported access keys {sorted(extra)}")
        tags = validate_tags(access.get("tags") or [])
        return {"accessTags": tags} if tags else {}

    def update_input(self, access: Mapping[str, Any]) -> dict[str, Any]:
        """The access field of an update input: 0.2.18 requires it, 0.2.21 sends none (an update keeps the tags)."""
        return {} if self.tags_native else self.access_input(access)


DIALECT_0218 = GraphDialect("0.2.18", tags_native=False)
DIALECT_0221 = GraphDialect("0.2.21", tags_native=True)
DIALECTS: dict[str, GraphDialect] = {d.version: d for d in (DIALECT_0218, DIALECT_0221)}


def dialect_for(version: str | None) -> GraphDialect:
    """The dialect of ``version`` (``None`` means the pinned 0.2.18); an unknown version is refused."""
    if not version:
        return DIALECT_0218
    try:
        return DIALECTS[version]
    except KeyError:
        raise ContractError(ErrorCode.INVALID_INPUT,
                            f"no Tiled graph dialect for version {version!r} (known: {sorted(DIALECTS)})") from None


__all__ = ("DIALECTS", "DIALECT_0218", "DIALECT_0221", "GraphDialect", "POLICY_REJECTION", "TAG_RE", "dialect_for",
           "validate_tags")
