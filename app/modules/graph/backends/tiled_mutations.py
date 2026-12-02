"""Write client for Tiled Graph (T08B; catalog K-06 selective, rewritten). Two schema shapes, see :mod:`.tiled_dialect`.

Only the importer uses this. Differences from the donor ``mutations.py`` (K-06 notes: "no global
resets, enforce namespace/ownership and explicit capabilities"):

* No reset, no bulk delete, no namespace changes, no ``upsert_entity`` (0.2.18 has no upsert and
  URIs are not unique: reconciliation is by complete scan, never by "find then write").
* Observed shapes (``docs/adr/evidence/tiled/capabilities_0.2.18.md``, re-checked on 0.2.21): properties are
  create-only. The ``blob`` shape (0.2.18 and the ALS dev build) fails an update unless ``accessBlob`` is sent, so every
  update method passes the access mapping through; the ``tags`` shape (0.2.21) takes no access field on updates.
* ``update_entity`` and ``delete_link`` refuse a record that does not carry the F2W literature
  owner marker for the caller's graph (client-side owner check; the server has none).
* Transport failures are ``UNAVAILABLE`` and mean "outcome unknown": callers reconcile by scan.

Adapted from als-computing/forge_rsoxs_analysis src/forge/kg/mutations.py (BSD-3-Clause).
"""

from __future__ import annotations

from collections.abc import Mapping
import logging
from typing import Any, cast

import requests

from ...deployment.tiled_config import TiledBuild, profile_build
from ...metrics import counted
from ..identity_adapter import GRAPH_KEY, LITERATURE_OWNER, OWNER_KEY
from ..ports import ContractError, ErrorCode, TruncatedGraphRead
from .tiled_client import TiledCredentialRejected, TiledGraphClient
from .tiled_dialect import POLICY_REJECTION, TAGS, GraphShape, shape_from_fields

logger = logging.getLogger(__name__)

_ENTITY_FIELDS = "id name entityType uri properties"
_LINK_TOKEN = "@LINK_FIELDS@"  # replaced per client by the introspected shape's link selection
_ENTITY_PAGE = "query($l: Int!, $o: Int!) { entities(limit: $l, offset: $o) { " + _ENTITY_FIELDS + " } }"
_TYPED_ENTITY_PAGE = ("query($t: String!, $l: Int!, $o: Int!) { entities(entityType: $t, limit: $l, offset: $o) { "
                      + _ENTITY_FIELDS + " } }")
_LINK_PAGE = "query($l: Int!, $o: Int!) { links(limit: $l, offset: $o) { " + _LINK_TOKEN + " } }"
_LINKS_BY_SUBJECT = ("query($s: ID!, $l: Int!, $o: Int!) { links(subjectId: $s, limit: $l, offset: $o) { "
                     + _LINK_TOKEN + " } }")
_LINKS_BY_OBJECT = ("query($s: ID!, $l: Int!, $o: Int!) { links(objectId: $s, limit: $l, offset: $o) { "
                    + _LINK_TOKEN + " } }")
_ENTITY_BY_ID = "query($i: ID!) { entity(id: $i) { " + _ENTITY_FIELDS + " } }"
_CREATE_ENTITY = "mutation($i: CreateEntityInput!) { createEntity(input: $i) { id } }"
_CREATE_LINK = "mutation($i: CreateLinkInput!) { createLink(input: $i) { id } }"
_UPDATE_ENTITY = "mutation($id: ID!, $i: UpdateEntityInput!) { updateEntity(id: $id, input: $i) { id uri } }"
_DELETE_LINK = "mutation($id: ID!) { deleteLink(id: $id) }"
_DELETE_ENTITY = "mutation($id: ID!) { deleteEntity(id: $id) }"


def _owned_by(row: Mapping[str, Any], graph_id: str) -> bool:
    props = row.get("properties")
    return isinstance(props, Mapping) and props.get(OWNER_KEY) == LITERATURE_OWNER \
        and props.get(GRAPH_KEY) == graph_id


class TiledMutationClient(TiledGraphClient):
    """:class:`TiledGraphClient` that may also send the importer's mutations.

    The credential is the configured runtime writer (``from_external``/``from_managed``);
    nothing here accepts a user token. ``blind_cascade`` is set for a server that enforces an access policy
    (:mod:`.tiled_dialect`): ``delete_entity`` is refused there.
    """

    def __init__(self, *args: Any, build: TiledBuild | None = None, blind_cascade: bool = False,  # noqa: ANN401  # Any: forwards the base constructor
                 **kwargs: Any) -> None:  # noqa: ANN401  # Any: forwards the base constructor
        super().__init__(*args, **kwargs)
        self.blind_cascade = blind_cascade
        #: The deployment profile's Tiled build (:data:`PROFILE_TILED_BUILD`): its version guard and required schema
        #: shape are confirmed once, before the first read or write. ``None`` skips the check (tests, fakes).
        self._build = build
        self._verified = build is None
        #: The write shape: ``accessTags`` until the first confirmation replaces it with the introspected one.
        self.shape: GraphShape = TAGS

    def _confirm(self) -> None:
        """Check the server's ``library_version`` against the profile's build and take the write shape from its schema."""
        build = self._build
        assert build is not None
        if build.version is None:
            raise ContractError(ErrorCode.UNAVAILABLE,
                                f"Tiled at {self.base_url}: this profile's Tiled build has not been measured, refusing "
                                "to read or write (see the O-T1 amendment)")
        try:
            resp = self._session.get(f"{self.base_url}/api/v1/", headers=self._headers(), timeout=self._timeout,
                                     verify=self._verify)
            version = str(resp.json().get("library_version"))
        except (requests.RequestException, ValueError, AttributeError):
            raise ContractError(ErrorCode.UNAVAILABLE, f"Tiled at {self.base_url} did not report its version") from None
        if not build.accepts(version):
            raise ContractError(ErrorCode.UNAVAILABLE,
                                f"Tiled at {self.base_url} runs {version}; F2W is configured for "
                                f"{build.version}{'*' if build.family else ''} (F2W_TILED_EXPECTED_VERSION)")
        if build.family and version != build.measured:
            logger.warning("Tiled at %s reports %s, in the accepted family %s* (measured %s)", self.base_url, version,
                           build.version, build.measured)
        try:
            resp = self._session.post(self.endpoint, json={"query": '{ __type(name: "UpdateLinkInput") { inputFields '
                                                                    '{ name } } }'},
                                      headers=self._headers(), timeout=self._timeout, verify=self._verify)
            fields = [f["name"] for f in resp.json()["data"]["__type"]["inputFields"]]
        except (requests.RequestException, ValueError, KeyError, TypeError):
            raise ContractError(ErrorCode.UNAVAILABLE,
                                f"Tiled at {self.base_url} did not answer the graph schema query") from None
        shape = shape_from_fields(fields)
        if build.shape and shape.name != build.shape:
            raise ContractError(ErrorCode.UNAVAILABLE,
                                f"Tiled at {self.base_url} has the {shape.name!r} graph schema; this profile requires "
                                f"{build.shape!r}")
        self.shape = shape
        self._verified = True

    def _ensure_verified(self) -> None:
        """Confirm the server (version guard and schema shape) before anything is built for it."""
        if not self._verified:
            self._confirm()

    def _doc(self, template: str) -> str:
        """``template`` with this server's link selection (confirms the server on first use)."""
        self._ensure_verified()
        return template.replace(_LINK_TOKEN, self.shape.link_fields)

    @classmethod
    def from_external(cls, cfg: Any, *, session: object = None) -> TiledMutationClient:  # noqa: ANN401  # Any: ExternalTiledConfig
        """Client for an external (connect-only) Tiled: the profile's build is confirmed on first use; blind cascade."""
        client = super().from_external(cfg, session=session)
        assert isinstance(client, TiledMutationClient)  # the base constructs with cls(...)
        client._build = profile_build(cfg.profile)
        client._verified = False
        client.blind_cascade = True
        return client

    @classmethod
    def from_managed(cls, server: Any, *, session: Any = None) -> TiledMutationClient:  # noqa: ANN401  # Any: managed server handle
        """Client for a running managed server: the profile's build is confirmed on first use."""
        client = super().from_managed(server, session=session)
        assert isinstance(client, TiledMutationClient)  # the base constructs with cls(...)
        client._build = profile_build(server.config.profile)
        client._verified = False
        return client

    @counted("tiled", "write")
    def mutate(self, document: str, variables: Mapping[str, Any]) -> dict[str, Any]:
        """POST one mutation; never retried (a retry could duplicate a create)."""
        if not self._verified:
            self._confirm()
        try:
            resp = self._session.post(self.endpoint, json={"query": document, "variables": dict(variables)},
                                      headers=self._headers(), timeout=self._timeout, verify=self._verify)
        except requests.RequestException as exc:
            raise ContractError(ErrorCode.UNAVAILABLE,
                                f"Tiled graph at {self.base_url} is unavailable ({type(exc).__name__}); "
                                "the write outcome is unknown, reconcile by scan") from None
        if resp.status_code in (401, 403):
            raise TiledCredentialRejected(f"Tiled graph rejected the writer credential "
                                          f"(HTTP {resp.status_code})", resp.status_code)
        if resp.status_code >= 500 or resp.status_code == 404:
            raise ContractError(ErrorCode.UNAVAILABLE, f"Tiled graph answered HTTP {resp.status_code}")
        try:
            body = resp.json()
        except ValueError:
            raise ContractError(ErrorCode.UNAVAILABLE, "Tiled graph sent a non-JSON body") from None
        errors = body.get("errors") if isinstance(body, dict) else None
        if errors:
            message = str((errors[0] or {}).get("message", ""))[:500]
            denied = "Not permitted" in message or message.startswith(POLICY_REJECTION)
            code = ErrorCode.DENIED if denied else ErrorCode.INTERNAL
            raise ContractError(code, f"Tiled graph mutation failed: {message}")
        data = body.get("data") if isinstance(body, dict) else None
        if not isinstance(data, dict):
            raise ContractError(ErrorCode.UNAVAILABLE, "Tiled graph returned no data object")
        return data

    # -- complete reads -------------------------------------------------------------------
    def _scan(self, document: str, key: str, page_size: int, max_rows: int,
              variables: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        seen: set[str] = set()
        while True:
            limit = min(page_size, max_rows - len(rows))
            if limit <= 0:
                raise TruncatedGraphRead(f"tiled.{key} scan", max_rows)
            page = self.query(document, {**dict(variables or {}), "l": limit, "o": len(rows)}).get(key) or []
            if any(r["id"] in seen for r in page):
                raise ContractError(ErrorCode.CONFLICT, f"the {key} listing changed while it was read",
                                    retryable=True)
            seen.update(r["id"] for r in page)
            rows.extend(page)
            if len(page) < limit:
                break
        return rows

    def scan_entities(self, *, page_size: int = 500, max_rows: int = 200_000,
                      entity_type: str | None = None) -> list[dict[str, Any]]:
        """Every entity (all owners), or every entity of ``entity_type`` as other readers list them.

        Raises ``TruncatedGraphRead`` rather than returning a partial list.
        """
        if entity_type is not None:
            return self._scan(_TYPED_ENTITY_PAGE, "entities", page_size, max_rows, {"t": entity_type})
        return self._scan(_ENTITY_PAGE, "entities", page_size, max_rows)

    def entity(self, entity_id: str) -> dict[str, Any] | None:
        """One entity by UUID (any owner, any state), or ``None`` when it does not exist."""
        row = self.query(_ENTITY_BY_ID, {"i": entity_id}).get("entity")
        return cast(dict[str, Any] | None, row)

    def links_of(self, entity_id: str, *, page_size: int = 500, max_rows: int = 100_000) -> list[dict[str, Any]]:
        """Every link attached to ``entity_id`` in either direction (all owners), de-duplicated by id."""
        rows = self._scan(self._doc(_LINKS_BY_SUBJECT), "links", page_size, max_rows, {"s": entity_id})
        seen = {r["id"] for r in rows}
        for row in self._scan(self._doc(_LINKS_BY_OBJECT), "links", page_size, max_rows, {"s": entity_id}):
            if row["id"] not in seen:
                rows.append(row)
        return rows

    def scan_links(self, *, page_size: int = 500, max_rows: int = 500_000) -> list[dict[str, Any]]:
        """Every link (all owners), with its access field."""
        return self._scan(self._doc(_LINK_PAGE), "links", page_size, max_rows)

    # -- writes ---------------------------------------------------------------------------
    def create_entity(self, *, entity_type: str, name: str, uri: str, properties: Mapping[str, Any],
                      access_blob: Mapping[str, Any]) -> str:
        """``createEntity``; returns the server UUID."""
        self._ensure_verified()
        data = self.mutate(_CREATE_ENTITY, {"i": {"entityType": entity_type, "name": name, "uri": uri,
                                                  "properties": dict(properties),
                                                  **self.shape.access_input(access_blob)}})
        return cast(str, data["createEntity"]["id"])

    def create_link(self, *, subject_id: str, predicate: str, object_id: str, properties: Mapping[str, Any],
                    access_blob: Mapping[str, Any]) -> str:
        """``createLink``; returns the server UUID."""
        self._ensure_verified()
        data = self.mutate(_CREATE_LINK, {"i": {"subjectId": subject_id, "predicate": predicate,
                                                "objectId": object_id, "properties": dict(properties),
                                                **self.shape.access_input(access_blob)}})
        return cast(str, data["createLink"]["id"])

    def set_entity_uri(self, row: Mapping[str, Any], graph_id: str, uri: str,
                       access_blob: Mapping[str, Any]) -> None:
        """``updateEntity`` of ``uri`` only (the ``blob`` shape adds the access field it requires); owned rows only."""
        if not _owned_by(row, graph_id):
            raise ContractError(ErrorCode.DENIED, "refusing to modify a record F2W literature does not own")
        self._ensure_verified()
        self.mutate(_UPDATE_ENTITY, {"id": row["id"], "i": {"uri": uri, **self.shape.update_input(access_blob)}})

    def set_entity_state(self, row: Mapping[str, Any], graph_id: str, *, uri: str, entity_type: str,
                         access_blob: Mapping[str, Any]) -> None:
        """``updateEntity`` of ``uri`` and ``entityType`` together (T08C stage/retire/promote); owned rows only.

        The type change is what keeps staged and retired records out of other readers' type-filtered
        listings (``f2w:Staged`` / ``f2w:Retired``, T20C P3); properties are create-only and stay as they are.
        """
        if not _owned_by(row, graph_id):
            raise ContractError(ErrorCode.DENIED, "refusing to modify a record F2W literature does not own")
        self._ensure_verified()
        self.mutate(_UPDATE_ENTITY, {"id": row["id"], "i": {"uri": uri, "entityType": entity_type,
                                                         **self.shape.update_input(access_blob)}})

    def delete_link(self, row: Mapping[str, Any], graph_id: str) -> None:
        """``deleteLink`` for an owned link only."""
        if not _owned_by(row, graph_id):
            raise ContractError(ErrorCode.DENIED, "refusing to delete a record F2W literature does not own")
        self.mutate(_DELETE_LINK, {"id": row["id"]})

    def delete_entity(self, row: Mapping[str, Any], graph_id: str) -> None:
        """``deleteEntity`` for an owned entity only (T08D purge and abandon-plan).

        The delete cascades into every attached link of every owner (T20C P1/P2), so callers must
        read the entity's links immediately before and refuse when any is foreign; this method only
        enforces ownership of the entity itself, and refuses outright on a server whose access policy
        hides links from the writer (``blind_cascade``).
        """
        if not _owned_by(row, graph_id):
            raise ContractError(ErrorCode.DENIED, "refusing to delete a record F2W literature does not own")
        if self.blind_cascade:
            raise ContractError(ErrorCode.DENIED,
                                "deleteEntity would also delete links this writer cannot "
                                "read (another principal's private links); the record is retired, not deleted")
        self.mutate(_DELETE_ENTITY, {"id": row["id"]})
