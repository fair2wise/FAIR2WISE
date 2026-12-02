# Design only, for the owner's review: `als-hub-dev` image for the ALS Computing Hub developer compose (2026-11-30)

Nothing on this page is built or applied. Nothing under `docker/`, `deploy/`, the `Dockerfile`, `pixi.toml` or the locks was
touched, nothing was pushed, and no model call was made (0 CBORG calls). Work lives on the local branch `als-hub-dev`
(worktree outside the repository). The only file edited is this page and its `mkdocs.yml` nav line.

Target: the hub's developer compose (`docker-compose.yaml` in `als_computing_hub`, branch `feature/traefik`; there is no
`docker-compose.dev.yml` in that checkout, so this page uses `docker-compose.yaml`), its own `ghcr.io/bluesky/tiled:0.2.21`
service, and an F2W image pulled from ghcr.io.

## Summary: how large this is

| Question | Answer |
|---|---|
| Does F2W run against the hub's Tiled 0.2.21 as it is? | **No.** 3310 tests pass, 186 fail or error. 18 are the version-pin assertions (expected). 163 are three real incompatibilities in the graph GraphQL schema and the access-tag compiler, and 5 more are downstream or old-schema probes (section 2). The graph write path (`accessBlob`) cannot publish. |
| Is the hub's Tiled ready for F2W to write? | **Not yet, on the hub side.** Its tag compile step (`compile_tags`) uses an API that 0.2.21 removed, and 0.2.21 reads tags from the catalog DB, not from `compiled_tags.db` (section 3, 6). With no tags defined, a non-admin principal can only write owner-private nodes. |
| Does an image profile for it exist? | **No.** Features that need the single operator (schema generation, library, manual PDF) exist only with `local_trusted`, which is only valid with a managed loopback Tiled. The combination "single operator + external hub Tiled" needs a small code change (section 1). |
| Can GitHub build and publish it? | **Yes, mostly already.** `build-app.yml` builds natively on hosted amd64 and arm64 runners and has succeeded (section 4). What is missing is a variant, a trigger that runs on this branch, and a publish rule that is not "main only". |
| Does our span allowlist survive the hub's collector 0.120.0 and Jaeger 2.3.0? | **Yes, verified** with the hub's own `collector.yaml` unchanged (section 5). No collector change is required. |

Decisions I need are in the last section.

## 1. Profile and image tag `als-hub-dev`

**Existing profiles, and why none fits.**

| | `local` / `cluster` | `als-dev` / `als-prod` | wanted: `als-hub-dev` |
|---|---|---|---|
| Authorization | `local_trusted` (every caller is the operator) | `tiled_authenticated` (per-user sign-in) | `local_trusted` |
| Tiled | managed, bundled, loopback | external, one fixed ALS URL | external, URL from env, private network |
| Writer credential | generated into the Tiled data dir | `F2W_TILED_WRITER_SECRET_FILE` | `F2W_TILED_WRITER_SECRET_FILE` |
| Library, schema generation, manual PDF | on (`library_service`, `library.*` capabilities) | off (`idle_service`; `library.*` is never granted to an ALS principal) | on |

`_mode_for(profile)` in `app/modules/security/authorization.py` makes `local` the only profile with `local_trusted`;
`PROFILE_MODES["local"] = ("managed",)` and `validate_external_url` accepts only loopback for it, and the profile JSONs
forbid `F2W_TILED_URL`. The hub's Tiled is `http://tiled:8000` on a Compose network, so every one of those rules refuses it.

**Proposal (smallest code change).** Keep the deployment profile `local` (so `local_trusted`, `LOCAL_ONLY_CAPABILITIES`
and every `is_local` check keep working, as `cluster` already does with `deployment_profile: "local"`) and add one image
profile file plus one Tiled-mode rule:

1. `docker/profiles/als-hub-dev.json` (new): `profile` and `image_tag` `als-hub-dev`, `deployment_profile` `local`,
   `authorization_mode` `local_trusted`, `tiled_mode` `external`, `bundles_tiled_server` false, `F2W_GATEWAY=off`,
   `F2W_WORKER_FACTORY=app.modules.workers.factories:library_service`, workdir and library on volumes, the `cluster`
   writable paths and tmpfs list, `F2W_SAFE_FETCH_TRUST_PROXY=0`. `forbidden_env`: the managed-server variables
   (`F2W_TILED_DATA_DIR`, `F2W_TILED_PYTHON`, `F2W_TILED_PORT`), `F2W_LOCAL_BIND`, every `*_PROXY` header variable and the
   secret-value variables. `required_env`: `F2W_TILED_URL`, `F2W_TILED_WRITER_SECRET_FILE`.
2. `app/modules/deployment/tiled_config.py`: `PROFILE_MODES["local"]` gains `external`, only when the image profile asks
   for it (`F2W_TILED_MODE=external`). `validate_external_url` for the local profile accepts a non-public host
   (a single-label Compose name, `*.svc`, a private or loopback IP) and still refuses any `*.als.lbl.gov` host. The
   managed-only variables stay forbidden in external mode (already the rule).
3. `Dockerfile`: a stage `als-hub-dev` from `runtime-base` (copy the profile JSON, set `F2W_DEPLOYMENT_PROFILE=local`,
   `GIT_COMMIT`), no Tiled environment. About 15 lines plus the stage in the list of final targets.
4. Tests: `tests/images` and `tests/ci` enumerate the variants; `scripts/ci/image_checks.py` and `release_manifest.py`
   enumerate `local`, `als-dev`, `als-prod`; each needs the fourth name.

**Single-operator identity, no proxy headers.** `local_trusted` already ignores every identity header
(`TRUST_CLAIM_HEADERS`: `x-forwarded-user`, `x-remote-user`, `x-f2w-*`, ...). The caller is `local-operator` with every
capability, including `trace.read_any` (raw traces with source text) and `graph.publish`. The consequence is the one the
`deploy/hub` README already states: whoever reaches the container is the operator. The compose draft therefore joins only
`web`, `tiled` and `observability`, publishes no port, and routes only through the hub's Traefik on `127.0.0.1`.

**Workdir and library on volumes.** `F2W_WORKDIR=/var/lib/fair2wise/state/session` (state volume, single writer) and
`F2W_LIBRARY_DIR=/var/lib/fair2wise/library` (second volume), as in the `cluster` profile. The root filesystem stays
read-only; `/tmp` is a 4 GiB tmpfs (Docling renders PDF pages there).

**No egress proxy.** The image does not read a proxy; `F2W_SAFE_FETCH_TRUST_PROXY=0` keeps the SSRF guard from trusting
a proxy-supplied address. Egress is direct: the container needs `api.cborg.lbl.gov` (or the configured model host) and,
for the harvester, the literature hosts. Nothing in the hub compose restricts egress, so nothing needs allowlisting.
The collector is a non-public single-label name and is added to `NO_PROXY` by the supervisor when tracing is on.

**Features this profile enables.** Because the profile is `local_trusted` with `library_service`:

| Feature | Capability | Enabled | What it needs |
|---|---|---|---|
| Schema generation | `library.author_schema` | yes | the library volume, a model (`CBORG_API_KEY`), the state volume |
| Manual PDF | `library.upload`, `library.index`, `library.extract` | yes | the library volume, `/tmp` tmpfs 4 GiB, Docling weights (already in the image, offline), a model for extraction |
| Repair (relation repair job, graph edit) | `graph.edit`, `ops.run`, `curation.approve` | yes | the state volume; publishing the repaired graph needs a Tiled write (section 3) |
| Publish a KG to Tiled | `graph.publish` | **blocked until the Tiled-schema fix** | section 2 |

If the owner prefers a deliberately smaller profile, the alternative is `idle_service` (no library worker, no schema
generation, no manual PDF) with `local_trusted` kept for chat, trace and graph read. That is one value in the profile JSON.

## 2. Tiled-backed suites against Tiled 0.2.21 (we test on 0.2.18)

**Method.** A separate venv with `tiled[server]==0.2.21`, every other package held at the 0.2.18 environment's versions
(`~/.cache/f2w-als-hub-dev/venv-tiled-0221`). Worktree of `forge_merge` at fab29638, no `.env` in any ancestor, `env -i`,
own `HOME`. The version pin constant `PINNED_TILED_VERSION` was patched to `0.2.21` in the worktree for the run only
(not committed; the patch is `pin_0221.patch` in the session scratchpad), because the lifecycle refuses any other version.
Suites run: `tests/tiled`, `security_live`, `graph`, `graph_import`, `api_v1_live`, `api_wiring`, `images`, `deployment`,
`operations`, `rehearsal`, `tracing`, `commands`, `contracts/legacy_ui`, `coverage_t27`, `ci`, `packaging`, `evals_binary`,
`e2e/live_backend/full` (3507 tests, 16 min 36 s, 3 workers).

**Result: 3310 passed, 125 failed, 61 errors, 11 skipped.** The same 29 test files on Tiled 0.2.18 (stock pin, same machine): 552 passed, 2 skipped, 0 failed, so every failure below comes from the version change.

| # | Cause | Tests | What it would take |
|---|---|---|---|
| A | `accessBlob` was replaced by `accessTags` (a list of strings) on `Link` output, `CreateEntityInput`, `UpdateEntityInput`, `CreateLinkInput`, `UpdateLinkInput`. Every query that selects `accessBlob` fails, which is also the shared test fixture, hence 57 setup errors. | 154 | The publication and replacement code passes `access_blob` as a mapping through about 60 references (`tiled_mutations.py`, `tiled_json.py`, `corpus_scope.py`, `corpus_purge.py`, `save_recovery.py`, `legacy_save.py`, `replacement_step.py`, `local_save.py`). The mutation layer is the one place that talks GraphQL: change `_LINK_FIELDS` and the four mutation inputs there, carry a list of tags instead of a blob, and key the field names on the server version reported by the capability check (0.2.18 and 0.2.21 cannot both be served by one query string). In 0.2.21 an update no longer needs the access field (the 0.2.18 "update fails without accessBlob" defect is gone), which simplifies the call sites. Medium: a day of work plus re-recording the capability facts. |
| B | `Entity.nodeId` is now `isNodeBound` (Boolean) and the new `nodePathParts: [String!]` replaces `nodeId` on `CreateEntityInput`, `UpdateEntityInput` and as an `entities(...)` argument; the `catalogNodeId` query is gone. | 5 (the failing probes); the lookup already falls back when `nodeId` is unsupported (`tiled_lookup.py:964`) | Extend the same fallback to the new names; `tiled_lookup.py` reads `nodeId` in 8 places. Small. |
| C | `AccessTagsCompiler.compile()` is now `async`, has no `.connection`, and takes database settings; tag definitions live in the **catalog database** (the access policy no longer takes a `tags_db`). Our fixture's `_compile_tags` in `_tiled_entry.py` calls the old synchronous API. | 4 (the ACL fixture and its tests) | Rewrite `_compile_tags` against the catalog database (`asyncio.run(compiler.compile())` with the catalog's settings) and change `render_server_config` accordingly. **The tag-policy behaviour of 0.2.21 is therefore untested by our suites** (owner-only reads, tag ownership, scope reduction). Small to medium; it needs the catalog to exist before compile. |
| D | Version-pin assertions: `PINNED_TILED_VERSION`, the pixi lock wheel and hash, the Dockerfile pin, `test_workflows`, fake servers that announce 0.2.18/0.2.19. | 18 | Follows the constant. Needs a re-pin decision, a new wheel hash in `pixi.lock` and the `Dockerfile` pin: those files are the owner's to approve. |
| E | Publication jobs end `failed` instead of `awaiting_review` (four end-to-end tests). | 4 | Downstream of A. |
| F | `test_auth_variant_service_writer_key_and_revocation` expects `isNodeBound` to be an unknown field (a 0.2.18 probe). | 1 | The test asserted the old schema; update the probe. |

New in 0.2.21 and not exercised by the old suites: `pyjwt` replaces `python-jose` (the `ecdsa`, `rsa` and `pyasn1` packages
drop out), and `opentelemetry-*` instrumentation packages are pulled in by `tiled[server]`. Neither broke a test.

**What this means.** The read paths, authentication, capability checks and lifecycle pass on 0.2.21. Writing a graph does
not, until A and B are fixed; the access-policy behaviour needs C before it can be called verified. I did not name or change
a pin target.

## 3. Authentication to the hub's Tiled, and what the hub's tags allow

**How F2W authenticates (external mode).** One technical writer credential: an API key sent as `Authorization: Apikey <key>`,
read from the file named by `F2W_TILED_WRITER_SECRET_FILE` (never an environment value; a value in
`F2W_TILED_WRITER_SECRET`, `F2W_TILED_API_KEY` or `F2W_TILED_WRITER_KEY` is refused). The file must be a regular file, mode
`0600` or `0400`, owned by the uid running F2W (10001): `check_private_file` refuses anything else. `F2W_TILED_WRITER_IDENTITY`
names the writer in receipts (`executed_as`). On connect F2W checks the version (exactly the pin), `whoami` for the writer
principal, and the graph mutation set. On the ALS profiles it also requires the `admin` role; for `als-hub-dev` the
requirement should be off (the hub's dev Tiled makes only `admin` an admin).

There is no end-user sign-in in `local_trusted`; users never reach Tiled through F2W.

**What the hub's Tiled does with it** (probed on Tiled 0.2.21 started from the hub's own `config/tiled/config.yml`, paths
remapped to a scratch directory; hub users `admin`, `staff`, `user`, empty tag database):

| Principal | `createEntity` with no tags | with `public` | with a tag that is not defined |
|---|---|---|---|
| `admin` (Tiled admin) | ok | ok | refused: "tag is not defined" |
| `staff`, `user` (role `user`) | ok | refused: only admins may apply `public` | refused |
| service principal with an API key | ok (owner-tagged `service:<uuid>`) | refused unless admin | refused |

Reading the policy source (`TagBasedAccessPolicy.init_node`):

- A node written with no tags gets the writer's own principal tag (`user:<id>` or `service:<uuid>`). Only that principal and
  admins can read it. The hub's own users cannot see F2W's graphs.
- A tag can be applied only if it is **defined** (in the catalog DB) and the writer is an **owner** of it, or is a Tiled admin.
  `user:` and `service:` tags can never be applied by hand. `public` is admin-only.
- An API key can be limited to tags and scopes; `scopes: ["inherit"]` takes the principal's.
- The hub's sample tag definitions (`tags/sample_tag_definitions.yaml`) define roles (`facility_user`, `data_contributor`,
  `facility_admin`) and `-processed` tags per ESAF and proposal; there is no tag for F2W knowledge graphs.

**What F2W needs from the hub side.**

1. A way to define tags in the catalog database under 0.2.21. The hub's `hub_client...compile_tags` writes a separate
   SQLite file with the old synchronous API (`compile()` then `.connection.close()`); in 0.2.21 `compile()` is async, there
   is no `.connection`, and the server reads definitions from the catalog DB. The mounted `compiled_tags.db` is not read.
2. One tag for F2W data, for example `fair2wise-kg`, with the F2W writer principal as an owner and a role that gives hub
   users `read:data` and `read:metadata` (and `write:*` only for the F2W principal). Without it, the choices are
   owner-private nodes (nobody else reads them) or running F2W as the Tiled admin (dev only; it can apply `public`).
3. A **service principal** for F2W and an API key for it (`POST /api/v1/auth/principal`, then
   `POST /api/v1/auth/principal/{uuid}/apikey`, as our own tests do), handed over as a file with mode 0600 owned by
   uid 10001. The hub config has no `single_user_api_key`, and its `dictionary` authenticator has fixed dev passwords
   (`admin/admin`, `staff/staff`, `user/user`) in `config.yml`.
4. A storage volume for Tiled (section 6): without it the catalog, the authentication DB and the API key are lost on
   every container recreate.

## 4. GitHub Actions: publishing ghcr.io images

**What exists** (`.github/workflows/build-app.yml`, `publish-image.yml`): native builds per platform (`ubuntu-latest` for
amd64, `ubuntu-24.04-arm` for arm64), post-build checks, a release manifest per platform, then a publish job that pushes the
tested bytes as an immutable `sha-<40 hex commit>-<variant>` multi-arch index and moves a channel tag (`:local`,
`:als-dev`, `:als-prod`) by registry-side re-tag. Credentials are the job's `GITHUB_TOKEN` with `packages: write`; no secret.

**Does the current recipe run on a hosted runner?** Yes, evidence: `fair2wise/FAIR2WISE` is public, and run 45255986279
(2026-11-23, `forge_merge`) built `local`, `als-dev` and `als-prod` on both hosted runners and succeeded (amd64 about
18 min, arm64 about 6 min; an earlier run took 32 min on amd64). Public repositories get the arm64 hosted runner at no cost.
Since commit e9ad8ffc the image build no longer runs on `forge_merge` pushes or pull requests, only on `main`,
`workflow_dispatch` and when called by `publish-image.yml`. I could not read repository variables or environments
(no `gh` login); `O06_APPROVED` and the two environments are the owner's.

**Design for `als-hub-dev`.**

| Item | Design |
|---|---|
| Variant | add `als-hub-dev` to the build matrix loop and to `image_checks.py` / `release_manifest.py` (section 1, item 4) |
| Tags | `sha-<40 hex>-als-hub-dev` (immutable, as today) and the moving channel tag `als-hub-dev`. A 7-character `sha` tag would break the "an existing tag never changes" rule on a collision; if you want it for humans, add it as a moving alias, never as the thing a compose file pins. |
| Platforms | linux/amd64 and linux/arm64, native runners, one multi-arch index (the Mac Studio is arm64; Linux dev hosts amd64) |
| Runs on this branch | new file `als-hub-dev-image.yml` with `push: branches: [als-hub-dev]` and `workflow_dispatch`, one variant, concurrency group `als-hub-dev-image-${{ github.ref }}`. `workflow_dispatch` of the existing `build-app.yml` cannot target a branch while the default-branch copy is the old "project template" file. A separate workflow file with its own group cannot cancel any `forge_merge` run (`forge-merge-ci.yml` groups by workflow and ref). |
| Push permissions | `permissions: contents: read, packages: write` on the publish job only; `GITHUB_TOKEN`; no PAT. Login with `docker/login-action` or the existing `docker login --password-stdin` step. |
| Where it may publish | today only a protected default branch or `v*` tag, behind `O06_APPROVED` and the `ghcr-publish` environment. A branch publish is a rule change; it needs your decision (see below). |
| Visibility | a new ghcr package is private. The hub's compose can pull anonymously only after the owner sets the package to public (GitHub UI, once). Until then `docker login ghcr.io` with a read token is needed. |
| Image path | `ghcr.io/<repository owner, lowercased>/fair2wise`: `fair2wise/fair2wise` from the upstream repository, `matesuu/fair2wise` from the fork. |
| Pinning a digest | the publish job already writes `release-publication.json` with each variant's multi-arch index digest and prints it in the step summary. The hub compose pins `image: ghcr.io/<owner>/fair2wise@sha256:<index digest>`; the tag stays only as a comment. Verify with `docker buildx imagetools inspect ghcr.io/<owner>/fair2wise:als-hub-dev` (must list both platforms) before pinning. |
| Cost per build | one extra Dockerfile stage on top of the shared `runtime-base`, no Tiled environment (about 1.2 GB smaller than `local`). Budget about 35 GB transient per build locally (not on a runner). |

## 5. Environment names, OTEL mapping, collector and Jaeger

| Purpose | Variable | Notes |
|---|---|---|
| Tiled URL | `F2W_TILED_URL` | `http://tiled:8000` (service name on the `tiled` network) |
| Tiled credential | `F2W_TILED_WRITER_SECRET_FILE` | path to a 0600 file owned by uid 10001 |
| Writer name | `F2W_TILED_WRITER_IDENTITY` | `f2w-writer`; must not be `local-operator` |
| Workdir | `F2W_WORKDIR` | on the state volume (profile default) |
| Jobs DB | `F2W_JOB_DB` | `<workdir>/operations/jobs.sqlite3` (profile default) |
| Library | `F2W_LIBRARY_DIR` | on the library volume (profile default) |
| Model | `CBORG_API_KEY` | taken from the host environment, never written to a file |
| Tracing on | `F2W_OTEL_ENABLED` | hub name `OTEL_ENABLED` is **not** forwarded by F2W; the compose entry maps it: `${F2W_OTEL_ENABLED:-${OTEL_ENABLED:-false}}` |
| Service name | `OTEL_SERVICE_NAME` | `f2w` (hub uses `als-computing-hub`) |
| Collector | `OTEL_EXPORTER_OTLP_ENDPOINT` | `http://otel-collector:4318`; F2W posts to `/v1/traces` and, with `F2W_METRICS_ENABLED`, `/v1/metrics` |
| Optional | `OTEL_TRACES_SAMPLER`, `OTEL_TRACES_SAMPLER_ARG`, `F2W_OTEL_MIN_SPAN_MS`, `F2W_OTEL_TRACE_MODULES`; leave `F2W_OTEL_TRACE_FUNCTIONS` unset (empty turns function tracing off) | |

**Verified against the hub's pipeline.** I ran `otel/opentelemetry-collector-contrib:0.120.0` with the hub's
`config/otel/collector.yaml` unchanged and `jaegertracing/jaeger:2.3.0`, and emitted spans from F2W's own tracing module
(`app.modules.tracing`), including attributes that must never leave: `url.query` with an OAuth-style code, `http.target`,
`f2w.paper.name` (a paper title) and `f2w.user` (an e-mail address). Result in Jaeger service `f2w`: spans `POST /chat`,
`job.stage` and `llm.call KG-RAG-judge` arrived with only allowlisted attributes; the four forbidden ones were absent.
The collector's span metrics appeared per span name with `service_name="f2w"`. The test containers are removed.

What the hub side needs, and does not need:

- **Nothing required.** The allowlist is enforced in F2W before export (`app/modules/tracing/safe.py`: exact keys, no
  suffix rule, 128-character values, no e-mail, no `?query`, no secret value). The hub's `transform/redact` processor only
  touches `url.query` and `http.target`, which F2W never sends; it stays harmless.
- **Do not** add a processor that copies or re-adds attributes, and **do not** add `f2w.turn_id`, `f2w.job_id` or `url.path`
  to the `spanmetrics` dimensions: they are unbounded and would blow up the Prometheus series.
- **Optional** span-metric dimensions that are bounded: `f2w.stage`, `f2w.job_kind`, `f2w.llm.label`, `f2w.llm.status`,
  `http.route`. Today the hub's dimensions (`auth.*`, `authz.*`, `db.system`) match none of ours, so F2W spans get only
  `service_name`, `span_name`, `span_kind` and `status_code` labels.
- **Jaeger 2.3.0** with no config uses in-memory storage: traces are lost on restart and capped (100 000 by default).
  Its OTLP receivers (4317, 4318) are on by default, and the hub collector forwards over OTLP/gRPC to `jaeger:4317`
  with TLS off, which works. Nothing else is needed. F2W export is best effort: if the collector is down it logs one
  warning, drops spans and serves normally.
- Traces carry the resource attributes `f2w.profile`, `f2w.process` and `f2w.code_commit` (the image's `GIT_COMMIT`).

## 6. Draft compose service, Traefik labels, and problems in the hub compose

The draft below validates with `docker compose -f docker-compose.yaml -f <draft> --profile f2w config` against the hub
file (dummy env values). It is **not applied**: it lives in this page and in the session scratchpad.

```yaml
services:
  f2w:
    # Pin by digest once the publish workflow has produced one; the tag is only for humans.
    image: ghcr.io/OWNER/fair2wise@sha256:REPLACE_WITH_ALS_HUB_DEV_INDEX_DIGEST   # tag: als-hub-dev
    container_name: f2w
    profiles: [f2w]
    restart: unless-stopped
    stop_grace_period: 120s
    user: "10001:10001"
    read_only: true
    cap_drop: [ALL]
    security_opt:
      - no-new-privileges:true
    depends_on:
      tiled:
        condition: service_started
    environment:
      F2W_GATEWAY: "off"
      F2W_TILED_URL: ${F2W_TILED_URL:-http://tiled:8000}
      F2W_TILED_WRITER_SECRET_FILE: /run/f2w-secrets/tiled_writer
      F2W_TILED_WRITER_IDENTITY: ${F2W_TILED_WRITER_IDENTITY:-f2w-writer}
      F2W_WORKDIR: /var/lib/fair2wise/state/session
      F2W_LIBRARY_DIR: /var/lib/fair2wise/library
      F2W_OTEL_ENABLED: ${F2W_OTEL_ENABLED:-${OTEL_ENABLED:-false}}
      OTEL_SERVICE_NAME: ${F2W_OTEL_SERVICE_NAME:-f2w}
      OTEL_EXPORTER_OTLP_ENDPOINT: ${OTEL_EXPORTER_OTLP_ENDPOINT:-http://otel-collector:4318}
      CBORG_API_KEY:
    tmpfs:
      - /tmp:rw,size=4g,mode=1777
      - /run/fair2wise:rw,size=64m,uid=10001,gid=10001,mode=0755
      - /var/lib/fair2wise/cache:rw,size=512m,uid=10001,gid=10001,mode=0700
    volumes:
      - f2w-state:/var/lib/fair2wise/state
      - f2w-library:/var/lib/fair2wise/library
      - f2w-secrets:/run/f2w-secrets:ro
    networks: [tiled, observability, web]
    healthcheck:
      test: ["CMD", "curl", "-fsS", "http://127.0.0.1:8080/fair2wise/api/readyz"]
      interval: 15s
      timeout: 5s
      start_period: 120s
      retries: 6
    labels:
      - traefik.enable=true
      - traefik.http.routers.f2w.rule=(Host(`localhost`) || Host(`hub.localhost`)) && PathPrefix(`/fair2wise`)
      - traefik.http.routers.f2w.entrypoints=web
      - traefik.http.routers.f2w.priority=200
      - traefik.http.services.f2w.loadbalancer.server.port=8080
volumes:
  f2w-state:
  f2w-library:
  f2w-secrets:
```

**Traefik labels, reasoning.** The UI and API are built for the `/fair2wise` prefix, so there is **no** `stripprefix`
(stripping it would break asset URLs). The hub's `hub` router is `Host(\`localhost\`) || Host(\`hub.localhost\`)` (hub `main`, Traefik on `:8000`, provider network
`als_computing_hub_web`, so no `traefik.docker.network` label); a longer rule already wins in
Traefik v3, and `priority=200` makes that explicit and above the `tiled` router's 100. The hub owns `/`, so a redirect
middleware is not needed on this host. Do **not** attach `buffering-default@file`: it caps request and
response bodies at 10 MB and PDF uploads exceed that. Traefik's documented default `readTimeout` for an entrypoint is
60 s; a slow upload of a large PDF over it should be tested once (this I have not run).

**Secret file.** The writer key file must be 0600 and owned by uid 10001. A Compose bind-mounted `secrets:` file keeps the
host owner (the Mac user), so `check_private_file` would refuse it. The draft uses a named volume `f2w-secrets` filled once:

```sh
docker run --rm -i -v als_computing_hub_f2w-secrets:/s alpine sh -c \
  'umask 077; cat > /s/tiled_writer; chown 10001:10001 /s/tiled_writer' <<< "$KEY"
```

(the key is an alphanumeric string; the file is not the same as an environment value). The alternative is relaxing
the owner check for this profile, a code change I do not recommend.

**Other problems in the hub's `docker-compose.yaml`.**

1. `tiled` mounts `./tags/sample_compiled_tags.db:/tags/compiled_tags.db:rw` **twice** (lines 239 and 241), and the comment
   above the second one describes a `:U` option that is not there. The same service also mounts the whole `./tags:/tags:ro`,
   so the file is overlaid on a read-only directory.
2. More importantly, Tiled 0.2.21 does not read that file at all: `config/tiled/config.yml` has the `tags_db` block commented
   out and the 0.2.21 access policy reads tags from the catalog database. All three `/tags` mounts on `tiled` are dead
   weight, and with no tags defined every non-admin write is owner-private (section 3).
3. `tiled` has no `/storage` volume, yet its config puts the authentication DB, the catalog and `writable_storage` there
   (`/storage/auth.db`, `/storage/catalog.db`, `/storage/data`). Everything, including issued API keys, is lost when the
   container is recreated. The top-level volumes `tiled-data` and `filedata` are declared and never used; `tiled-data` looks
   like the intended `/storage`.
4. `hub_api` mounts `./tags/sample_*.db` read-write as well; two services writing the same SQLite file through a VM
   bind mount is a risk for the database.
5. Hub compile step (`hub_client.access_control.tiled_tags.compile_tags`) targets the removed Tiled API (section 3).
6. Traefik: `--api.insecure=true` serves the dashboard on `127.0.0.1:8089` with the container socket mounted (`:ro` does not
   make the Docker API read-only). Acceptable for a loopback-only dev stack; it must not be reused for anything shared.
7. `tiled` is published on `127.0.0.1:8001` and through Traefik; the `dictionary` authenticator uses fixed passwords and
   the secret key defaults to `dev-secret`. Dev only.
8. The `observe` profile must be on for the collector to exist; a `f2w` service with tracing enabled and no collector
   logs one export warning and carries on.

## What I ran and what I did not

- Ran: the Tiled-backed suites against 0.2.21 (section 2), the 0.2.18 baseline for the failing files, the hub's Tiled config
  on 0.2.21 with the probe in section 3, the collector 0.120.0 and Jaeger 2.3.0 check in section 5, and
  `docker compose config` on the draft. No image was built, nothing was pushed, no model was called.
- Did not run: the hub stack end to end with an F2W image (no image exists), the hub's Traefik with the draft labels,
  the publish workflow (no `gh` login here; the public API showed the 2026-11-23 build runs), a branch publish to ghcr.io.
- Temporary files: Tiled 0.2.21 venv and the log of every run are under `~/.cache/f2w-als-hub-dev` and the session
  scratchpad.

## Decisions for the owner

1. **Approve the code shape in section 1** (deployment profile stays `local`, new image profile file, `local` allows an
   external non-public Tiled URL). Alternative: a fourth deployment profile, which touches every `is_local` check.
2. **Tiled 0.2.21 versus 0.2.18 for the hub.** The hub's compose is on 0.2.21 and F2W cannot publish to it until A and B
   are fixed. Either F2W moves to a dual-version graph layer, or the hub's Tiled image is pinned to 0.2.18 for F2W. Moving
   the pin changes the `Dockerfile`, `pixi.toml` and `pixi.lock`; I propose it, I do not make it.
3. **Hub side**, for the hub maintainer: the tag compile fix and the storage volume (sections 3 and 6), and one tag
   `fair2wise-kg` owned by the F2W service principal.
4. **Publishing from a branch.** May `als-hub-dev` publish `:als-hub-dev` to ghcr.io from this branch (new workflow, no
   `O06_APPROVED` path), or only after a merge to `main`? And which owner: upstream `fair2wise` or the `matesuu` fork?
   A branch push is outward-facing; I have not pushed.
5. **Library features on.** Keep `library_service` (schema generation, manual PDF) in this profile, or start with
   `idle_service`?
6. **Free model smoke test.** Not needed for any of the above. If you want one schema-generation check against the hub
   stack later, I propose a cap of 20 calls on the free CBORG model, stated again before use.
