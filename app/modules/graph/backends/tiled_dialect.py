"""Access tags of Tiled 0.2.21's graph writes.

Every caller passes the opaque ``access`` mapping (``{}`` or ``{"tags": [...]}``); :func:`access_input` turns it into the
``accessTags`` field the server accepts on link, entity and their create inputs. No tags means the node is tagged with
the writer's own principal tag (private to it). An update changes only the fields it names, so it sends no access field.
A tag must be defined and owned by the writer, or the server rejects the write (see :data:`POLICY_REJECTION`).

``deleteEntity`` cascades into every link on the entity, whoever owns it. On a server that enforces an access policy a
link whose tags the writer cannot read (for example another principal's private ``user:`` link) is not returned by the
writer's pre-delete scan, so the "refuse when a foreign link exists" rule cannot see it and the cascade would delete it
silently. A client of such a server (``TiledMutationClient.blind_cascade``) therefore refuses ``delete_entity``; records
are retired by type instead.

``nodeId``/``isNodeBound`` appear only in the capability probes and the lookup read, which already falls back, so they are
not part of the write path.
"""

from __future__ import annotations

from collections.abc import Mapping
import re
from typing import Any

from ..ports import ContractError, ErrorCode

#: The selection of a link row, including its access field.
LINK_FIELDS = "id predicate subjectId objectId properties accessTags"
#: Prefix of the GraphQL error the access policy raises for a tag it refuses (undefined, not owned, ``public``).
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


def access_input(access: Mapping[str, Any]) -> dict[str, Any]:
    """The access field of a create input for ``access`` (``{}`` or ``{"tags": [...]}``)."""
    extra = set(access) - {"tags"}
    if extra:
        raise ContractError(ErrorCode.INVALID_INPUT, f"access tags only; unsupported access keys {sorted(extra)}")
    tags = validate_tags(access.get("tags") or [])
    return {"accessTags": tags} if tags else {}


__all__ = ("LINK_FIELDS", "POLICY_REJECTION", "TAG_RE", "access_input", "validate_tags")
