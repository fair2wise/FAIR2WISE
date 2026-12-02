# Report only: build and release of `als-hub-dev`, the library worker, and the OTEL mapping (2026-11-30)

Follows `design-als-hub-dev.md` after the owner's answers. Nothing here is built, pushed or applied.

## Decision 1: code shape (approved), diff not yet written

Deployment profile stays `local`; new image profile file; `local` may use a non-public external Tiled URL. The diff will
be shown to the owner before it merges anywhere. Planned files, for the size estimate only:
`docker/profiles/als-hub-dev.json`, `Dockerfile` (one stage), `app/modules/deployment/tiled_config.py` (profile modes and
`validate_external_url`), `app/api/local_publication.py` (below), the variant lists in `scripts/ci/*.py` and
`.github/workflows/*.yml` (below), and tests. `docker/`, `Dockerfile` and `deploy/` need approval before any edit.

## Decision 4: does the library worker need the loopback Tiled?

**No. The worker stays `library_service`; nothing falls back to `idle_service`.**

- `library_service` (`app/modules/workers/factories.py`) refuses to start only when `settings.is_local` is false, that is,
  on an ALS deployment profile. It never reads the Tiled mode, the managed config or a loopback address. `LibraryService`,
  schema generation, manual PDF upload, extraction and the harvester use the library volume, the state volume and the
  model, not Tiled.
- **One piece does depend on the managed Tiled: "Publish to Tiled".** `install_local_publication`
  (`app/api/local_publication.py`) calls `load_tiled_settings(environ).managed`, which is `None` for an external Tiled, so
  it logs "local publication not wired" and returns; `library/publish.py` and `LocalSaveProvider(managed=...)` then have no
  target. Everything else in the local feature set keeps working; publication to the hub's Tiled does not until the code
  change below is made.
- The change (part of decision 1): in `install_local_publication`, when `tiled.mode == "external"`, build the save provider
  over `TiledGraphClient.from_external(tiled.external)` (it already reads the writer secret file per request, with the
  `Apikey` scheme) instead of a managed server, keep the gate on the one configured target, and skip the managed
  `/healthz` readiness check (`check_tiled` already returns `None` unless the mode is `managed`).
  Publishing to 0.2.21 additionally needs the version-aware graph layer (`design-als-hub-dev-graph-layer.md`), or the
  temporary 0.2.18 hub Tiled in that page.

## Decision 3: building `als-hub-dev` without publishing, and cutting a release

Rules kept as they are: images are pushed only from the protected default branch or a protected `vX.Y.Z` tag, behind
`O06_APPROVED` and the `ghcr-publish` environment. The package owner is upstream: `ghcr.io/fair2wise/fair2wise`.

**Edits to add the variant (all need the owner's approval before they are made).**

| File | Change |
|---|---|
| `scripts/ci/image_checks.py` | `VARIANTS`, `TILED_MODE` (`external`), a Tiled URL rule for a non-ALS host, required mounts for the new profile |
| `scripts/ci/release_manifest.py`, `scripts/ci/promote_channel.py` | `VARIANTS` |
| `.github/workflows/build-app.yml` | the three loops `for variant in local als-dev als-prod` (build, checks), the `checks-*.json` list, `docker save` |
| `.github/workflows/publish-image.yml` | the `docker image inspect` and `--ref` lists, the dispatch `options`, and a step that moves `:als-hub-dev` in `ghcr-publish` (not in `ghcr-als-prod`) |
| tests | `tests/ci/test_workflows.py` (19 mentions of `als-prod`), `tests/ci/test_release_scripts.py` (13), `tests/images/` profiles, cluster, preflight, context, Dockerfile tests |

**Build on the branch without pushing images.** Three ways; I recommend the first.

1. **A pull request from `als-hub-dev` to `main`.** `build-app.yml` already runs `image-static-tests` and `build-candidates`
   (native amd64 and arm64) for pull requests, with `permissions: contents: read`, no registry login, and without the
   "save images" step (`github.event_name != 'pull_request'`). It builds and checks every variant, including the new one,
   and publishes nothing. Its concurrency group is `build-app-${{ github.ref }}` (the PR merge ref), so it cannot cancel a
   `forge_merge` run. This needs the branch pushed and a PR opened, which I have not done; say if that is allowed. A
   draft PR is enough.
2. **A local arm64 build** (`docker buildx build --platform linux/arm64 --target als-hub-dev`). One build costs about 10 GB
   of image plus 20 GB of cache. Today the host has about 21 GB free and the Colima VM about 17 GB, so this does not fit
   without pruning images that are not mine; I would not start it without a cleared disk.
3. A `workflow_dispatch` on the branch is not possible while the default branch holds the old `build-app.yml`.

**Cutting a release tag.**

1. The branch merges into `main` after the owner's review; the push to `main` already builds all variants and, with the
   variant added, publishes `sha-<40 hex>-als-hub-dev` (immutable) after the `ghcr-publish` approval and moves `:als-hub-dev`
   to that digest. (Rule D2.1 moves every channel on every merge to `main`; if you want `:als-hub-dev` to move only on a
   tag, that is one `if:` on the channel-move step.)
2. For a named release: tag the merged commit `vX.Y.Z` (the tag must be protected and match `vMAJOR.MINOR.PATCH`), push
   it, approve `ghcr-publish`. The run adds `vX.Y.Z-als-hub-dev` next to the sha tag (D2.5).
3. The run's `release-publication.json` artifact and step summary list each variant's multi-arch index digest. Pin the
   hub compose with `ghcr.io/fair2wise/fair2wise@sha256:<index digest>` after
   `docker buildx imagetools inspect` shows both platforms.
4. Package visibility: a new package is private; the owner sets it public once (GitHub UI) so the hub can pull without a login.
5. Rollback: `workflow_dispatch` with `variant=als-hub-dev`, an older published digest, `rollback=true` and a reason.

## Decision 7: OTEL mapping in the compose entry

Hub names to F2W names, no collector change. F2W does not read `OTEL_ENABLED` outside the container, so the entry maps it:

```yaml
    environment:
      F2W_OTEL_ENABLED: ${F2W_OTEL_ENABLED:-${OTEL_ENABLED:-false}}
      F2W_METRICS_ENABLED: ${F2W_METRICS_ENABLED:-${OTEL_ENABLED:-false}}
      OTEL_SERVICE_NAME: ${F2W_OTEL_SERVICE_NAME:-f2w}
      OTEL_EXPORTER_OTLP_ENDPOINT: ${OTEL_EXPORTER_OTLP_ENDPOINT:-http://otel-collector:4318}
```

- `OTEL_ENABLED=true` in the hub's `.env` turns on traces and metrics together, as it does for `hub_api`; either can be set
  alone with the `F2W_` names.
- Traces go to `<endpoint>/v1/traces` and metrics (only when `F2W_METRICS_ENABLED` is truthy **and** the endpoint is set)
  to `<endpoint>/v1/metrics`. The hub's collector already has an `otlp` receiver on 4318 and a metrics pipeline
  `otlp, spanmetrics -> prometheus`, so no change is needed. The traces path was run against the hub's collector and Jaeger
  (main page, section 5); **the metrics path was not run**.
- `OTEL_SERVICE_NAME` is `f2w` rather than the hub's `als-computing-hub`, so the two services stay apart in Jaeger and
  Prometheus. Compose substitution is applied by the host's `.env`; the `observe` profile must be on for the collector to
  exist, otherwise F2W logs one export warning and carries on.
