"""The two write shapes of Tiled's graph API: ``accessTags`` and ``accessBlob``.

``accessTags`` is Tiled 0.2.21's; ``accessBlob`` is 0.2.18's and that of the custom ``inherited_access`` build the
ALS dev server runs.

Every caller passes the opaque ``access`` mapping (``{}`` or ``{"tags": [...]}``); :class:`GraphShape` turns it into
what the server accepts. The shape is not read from a version string: it is taken from the server's introspected schema
(:func:`shape_from_fields`), and the per-profile version guard (:class:`~app.modules.deployment.tiled_config.TiledBuild`)
only decides whether the server is acceptable at all.

* ``tags`` (0.2.21): ``accessTags`` (a list of tag names) on links, entities and their create inputs. No tags means the
  node is tagged with the writer's own principal tag (private to it). An update changes only the fields it names, so it
  sends no access field. A tag must be defined and owned by the writer, or the server rejects the write (see
  :data:`POLICY_REJECTION`).
* ``blob`` (0.2.18): ``accessBlob`` (a JSON object) on links and on every create; ``updateEntity``/``updateLink`` fail
  unless ``accessBlob`` is sent, so every update carries it.

``deleteEntity`` cascades into every link on the entity, whoever owns it (both shapes). On a server that enforces an
access policy a link whose tags the writer cannot read is not returned by the writer's pre-delete scan, so the "refuse
when a foreign link exists" rule cannot see it. A client of such a server (``TiledMutationClient.blind_cascade``)
therefore refuses ``delete_entity``; records are retired by type instead.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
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
class GraphShape:
    """The GraphQL shape of one family of Tiled graph writes.

    Attributes:
        name: ``tags`` or ``blob``.
        tags_native: ``True`` for ``accessTags``, ``False`` for ``accessBlob``.
    """

    name: str
    tags_native: bool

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
            raise ContractError(ErrorCode.INVALID_INPUT, f"access tags only; unsupported access keys {sorted(extra)}")
        tags = validate_tags(access.get("tags") or [])
        return {"accessTags": tags} if tags else {}

    def update_input(self, access: Mapping[str, Any]) -> dict[str, Any]:
        """The access field of an update input: ``blob`` requires it, ``tags`` sends none (an update keeps the tags)."""
        return {} if self.tags_native else self.access_input(access)


TAGS = GraphShape("tags", tags_native=True)
BLOB = GraphShape("blob", tags_native=False)
SHAPES: dict[str, GraphShape] = {s.name: s for s in (TAGS, BLOB)}


def shape_from_fields(update_link_fields: Collection[str]) -> GraphShape:
    """The shape of a server from the input fields of its ``UpdateLinkInput``; anything else is refused."""
    fields = set(update_link_fields)
    if "accessTags" in fields and "accessBlob" not in fields:
        return TAGS
    if "accessBlob" in fields and "accessTags" not in fields:
        return BLOB
    raise ContractError(ErrorCode.UNAVAILABLE,
                        f"unrecognised Tiled graph schema: UpdateLinkInput has {sorted(fields)}, expected "
                        "accessTags or accessBlob")


__all__ = ("BLOB", "POLICY_REJECTION", "SHAPES", "TAGS", "TAG_RE", "GraphShape", "shape_from_fields", "validate_tags")
