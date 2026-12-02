# Report only: a version-aware Tiled graph layer (0.2.18 and 0.2.21) for `als-hub-dev` (2026-11-30)

> **Superseded 2026-12-01.** The owner decided to target Tiled 0.2.21 only. `PINNED_TILED_VERSION`, the `tiled-server`
> pixi environment and the Dockerfile assertions are now 0.2.21; there is no 0.2.18 dialect, no `HUB_TILED_VERSIONS`, and the
> managed server compiles tags into its catalog database. Sections 2 and 4 below describe the dual-version plan and the
> temporary 0.2.18 hub path and are kept as a record. Section 3 (what changed in 0.2.21) is still accurate. The `*_0218`
> fact tests were re-checked on 0.2.21 and renamed; P6 reversed (an access-tag change on update now takes effect).

Follows `design-als-hub-dev.md`, section 2. Nothing here is built. No pin constant, `Dockerfile`, `pixi.toml` or lock is
changed or proposed for change. The probes below ran against Tiled 0.2.21 and 0.2.18 started from the hub's own
`config/tiled/config.yml`; the free-model rule did not come into play (0 model calls).

## 1. Is `accessBlob` -> `accessTags` contained in `tiled_mutations.py` and its callers?

**Yes for the GraphQL text, and the callers need no change.**

| Where | What it holds | Change |
|---|---|---|
| `app/modules/graph/backends/tiled_mutations.py` | the one place that writes: `_LINK_FIELDS` (read fragment with `accessBlob`), and the inputs of `create_entity`, `create_link`, `set_entity_uri`, `set_entity_state` (each sends `"accessBlob": dict(access_blob)`) | rewritten behind a dialect object (section 2) |
| `app/modules/deployment/tiled_capabilities.py` | per-version facts (`KNOWN_QUIRKS["0.2.18"]`, `update-requires-accessBlob`, `entity-accessBlob-not-readable`, the type probes) | add a `0.2.21` entry and version-keyed probes |
| about 12 caller modules (`tiled_json.py`, `corpus_scope.py`, `corpus_purge.py`, `save_recovery.py`, `legacy_save.py`, `replacement_step.py`, `local_save.py`, `local_publication.py`, ...) | a parameter `access_blob: Mapping[str, Any]`, about 60 references, passed straight down to the mutation layer | none: they never look inside the mapping |
| `app/modules/graph/kg_update.py` (legacy splash) | its own `createEntity`/`createLink` with no access field | none |
| `app/modules/graph/backends/tiled.py` (read backend) | `ENTITY_FIELDS`/`LINK_FIELDS` without access fields | none |

No non-test call site builds a non-empty blob: the value is `{}` everywhere (no policy on the local Tiled). In 0.2.18 `{}`
meant "no tags"; in 0.2.21 the matching input is `accessTags` omitted, which gives the writer's own principal tag
(owner-private nodes). The tags only matter once the hub defines one (see `design-als-hub-dev-tiled-setup.md`).

Eleven test files mention `accessBlob`: four `*_0218.py` fact files that probe the old schema (they stay, pinned to
0.2.18) and the shared fixtures. Those fixtures produced the 57 setup errors.

## 2. Plan

1. **A dialect object, chosen once per client.** `TiledGraphClient` already runs the capability check at connect and learns
   `library_version`. Add `graph/backends/tiled_dialect.py` (about 120 lines) with two classes, `Dialect0218` and
   `Dialect0221`, and a table `{ "0.2.18": ..., "0.2.21": ... }`. Each provides:
   - `link_fields` (adds `accessBlob` or `accessTags`),
   - `access_input(access: Mapping) -> dict` (`{"accessBlob": {...}}` or `{"accessTags": [...]}` or `{}`),
   - `update_needs_access` (true for 0.2.18, false for 0.2.21: the "update fails without `accessBlob`" defect is gone),
   - `node_field` (`nodeId` or `isNodeBound`), `node_input` (`nodeId` or `nodePathParts`).
   An unknown version is refused as today (a version outside the table is `unsupported_version`).
2. **Mapping, in one place.** The opaque `access_blob` mapping keeps its name and type. For 0.2.21 the dialect reads
   `access.get("tags")` (a list of strings) and sends `accessTags`; an empty mapping sends nothing. The tags come from one new
   startup setting, `F2W_TILED_ACCESS_TAGS` (comma list, default empty), set where the publication step is built in
   `app/api/local_publication.py`, so no caller changes. For the hub: `fair2wise-kg`.
3. **Errors.** The policy rejects with `Access policy rejects access tags: ...` inside a GraphQL error (HTTP 200).
   `mutate()` maps that text to `ErrorCode.DENIED` with the tag name, so a missing or unowned tag reads as a setup
   problem, not `UNAVAILABLE`.
4. **The pin.** The profile sets `F2W_TILED_EXPECTED_VERSION=0.2.21` (the loader already honours it for external mode);
   `PINNED_TILED_VERSION` and the managed server stay 0.2.18. Both versions are then accepted only where a profile says so.
5. **Tests.**
   - Run the existing `*_0218` and graph suites on 0.2.18 unchanged (the dialect must leave them green).
   - Add `*_0221` fact files for 0.2.21 (below), and parametrize the shared fixtures by version with an env variable
     `F2W_TILED_PYTHON_0221`; tests skip when it is unset. Adding a second locked Tiled environment to CI is a `pixi.toml`
     and `pixi.lock` change, so it is **not** proposed here; the 0.2.21 suite runs locally from a venv until you decide.
   - Rewrite the fixture's `_compile_tags` (`_tiled_entry.py`) for 0.2.21 (item 6 of the table below).

**Effort (my estimate, for one person):** dialect and mutation layer 1 day; capability facts and error mapping 0.5 day;
`_compile_tags` and fixtures 1 day; the 0.2.21 fact tests (re-probing every 0.2.18 fact) 1 to 1.5 days; review and docs
0.5 day. About 4 to 4.5 days. The risky part is the re-probing, not the rewrite.

## 3. Everything else that changed in 0.2.21

Measured by diffing the two GraphQL schemas (`sdl_18` and `sdl_21` in the session scratchpad) and probing.

| # | Change | Effect on F2W |
|---|---|---|
| 1 | `accessBlob: JSON` -> `accessTags: [String!]` on `Link`, `CreateEntityInput`, `CreateLinkInput`, `UpdateEntityInput`, `UpdateLinkInput`. `Link.accessTags` is non-null. | section 1 |
| 2 | `Entity.nodeId: Int` -> `Entity.isNodeBound: Boolean!`; `nodeId` -> `nodePathParts: [String!]` on `CreateEntityInput`, `UpdateEntityInput` and as an `entities(...)` argument; the `catalogNodeId` query is removed. | The chat/listing read in `tiled_lookup.py` already falls back when `nodeId` is unknown (`_PAGE_QUERY_NO_NODEID`), so reads work. Only the capability probes and the 5 probe tests name it. F2W never sets `nodeId` on a write. |
| 3 | `AccessTagsCompiler.compile()` is `async`; no `.connection`; takes database settings; tags are stored in the **catalog database**, and `TagBasedAccessPolicy` no longer accepts `tags_db`. Principal tags (`user:<id>`, `service:<uuid>`) are generated by `load_principal_tags()` from the auth DB. | The fixture's `_compile_tags` breaks (4 tests), and so does the hub's `compile_tags`. A working replacement is in `design-als-hub-dev-tiled-setup.md`. Tag policy behaviour is untested by our suites until the fixture is rewritten. |
| 4 | Writing with `accessTags` needs the tag **defined** and the writer an **owner** (or a Tiled admin); `public` is admin-only; `user:`/`service:` tags cannot be applied by hand; no tags means the writer's own principal tag. | Probed (below). |
| 5 | `Entity` still has no readable access field (only `Link` has). | Same as 0.2.18: tags of an entity cannot be read back, only inferred from visibility. |
| 6 | `updateEntity` with only `uri` works without an access field. | Removes the 0.2.18 defect; the dialect drops the forced field. |
| 7 | Catalog migrations: a catalog created by 0.2.18 needs an explicit upgrade (`tiled catalog upgrade-database`); a 0.2.21 catalog is not readable by 0.2.18. | A version switch means a fresh `/storage`. Our ADR forbids F2W running the upgrade as a side effect. |
| 8 | `python-jose` replaced by `pyjwt`; `opentelemetry-*` instrumentation and `truststore` pulled in by `tiled[server]`. | None seen. Tiled itself can now emit OTEL if `OTEL_*` is set on its service; the hub's compose sets none. |
| 9 | API keys carry `access_tags` (a key can be limited to tags). | Optional hardening for the F2W key. |

**Unchanged in 0.2.21 (probed with the F2W writer key and the hub's config):** `uri` is not unique (two entities with the
same `uri` were created); entity `properties` are create-only (`UpdateEntityInput` has no `properties`); link endpoints
cannot change (`UpdateLinkInput` has only `predicate` and `accessTags`); `deleteEntity` **cascades into links of every owner**
(the writer's key deleted a link an admin had added to the entity, and a later `links` listing was empty). F2W's rule
"read the entity's links before a delete and refuse when any is foreign" therefore stays mandatory. Other 0.2.18 facts
(the `P1` to `P7` probes) are not re-verified and are the bulk of the test effort above.

## 4. Quick dev tag: running the hub's Tiled at 0.2.18 temporarily

**Viable, verified.** I started Tiled 0.2.18 with the hub's `config.yml`, only the `tags_db` block uncommented and pointing
at a copy of the hub's `tags/sample_compiled_tags.db`: the server starts, the three hub users log in, a service principal
and its API key work, and a write with F2W's `accessBlob` shape (`{}`) succeeds. F2W's pin (0.2.18) then matches the
external server and no graph-layer work is needed for that tag. The hub's own `compile_tags` works against 0.2.18 (it was
written for it), and the hub's code uses only the Tiled **client** 0.2.8 (`uv.lock`), not the server version.

What changes in the hub compose and config (draft, not applied):

```diff
   tiled:
-    image: ghcr.io/bluesky/tiled:0.2.21
+    image: ghcr.io/bluesky/tiled:0.2.18          # both tags exist for linux/amd64 and linux/arm64
     environment:
       TILED_CONFIG: /deploy/config/config.yml
       TILED_SECRET_KEY: ${TILED_SECRET_KEY:-dev-secret}
     volumes:
       - ./config/tiled/config.yml:/deploy/config/config.yml:ro
-      - ./tags:/tags:ro
       - ${BEAMLINES_HOST_DIR:-/global/beegfs/beamlines}:/global/beegfs/beamlines:ro
       - ./tags/sample_compiled_tags.db:/tags/compiled_tags.db:rw
-      # :U chowns the volume to the image's non-root user so the catalog is writable.
-      - ./tags/sample_compiled_tags.db:/tags/compiled_tags.db:rw
+      - tiled-data:/storage        # auth DB, catalog and API keys survive a recreate
```

```diff
 # config/tiled/config.yml
 access_control:
   access_policy: tiled.access_control.access_policies:TagBasedAccessPolicy
   args:
     provider: dictionary
-    # tags_db:
-    #   uri: sqlite:////tags/compiled_tags.db
+    tags_db:
+      uri: sqlite:////tags/compiled_tags.db
     access_tags_parser: tiled.access_control.access_tags:AccessTagsParser
```

Consequences to state plainly:

- Use a **fresh** `/storage` volume: a catalog written by 0.2.21 cannot be opened by 0.2.18.
- F2W's profile for this tag keeps `F2W_TILED_EXPECTED_VERSION` at its default (0.2.18); it needs only the profile and
  external-Tiled code from decision 1, not the dialect.
- Tags stay in the separate `compiled_tags.db`, written by the hub's `compile_tags` from one definitions YAML. The F2W tag
  `fair2wise-kg` must be added to that YAML; I did not test running the old compile twice with two YAMLs.
- Writes with tags use `accessBlob: {"tags": ["fair2wise-kg"]}`; `{}` leaves nodes visible only to the writer.
- It moves the hub away from its own 0.2.21 compose; use it only to unblock F2W while the dialect (about 4 days) is written.
