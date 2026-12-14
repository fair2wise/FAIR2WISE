# FAIR2WISE in the ALS Computing Hub (for Dylan)

This folder is a drop-in for the hub's developer compose: one service, `f2w`, that runs the hardened FAIR2WISE
`als-hub-dev` image behind the hub's Traefik, publishes knowledge graphs to the hub's own `tiled` service (Tiled
0.2.21) under the access tag `fair2wise-kg`, and sends OpenTelemetry traces to the hub's `otel-collector` (and from
there to Jaeger). Nothing in this repository starts it. It mirrors the `f2w` service proposed for the hub's
`docker-compose.yaml`, together with the hub-side pieces that cannot live here: a `tiled-data:/storage` volume on
`tiled`, the tag definition `config/tiled/fair2wise_tag_definitions.yaml`, and `scripts/f2w_tiled_setup.sh`.

Written against the hub's `main` with Traefik on `127.0.0.1:8000` and the provider network
`als_computing_hub_web`. **Not yet run as a container in the hub stack**: the publish path was run against a Tiled
0.2.21 started from the hub's own `config/tiled/config.yml`, and the compose file was checked with
`docker compose config`.

The image accepts any final Tiled release from 0.2.21 up to, not including, 0.3 (F2W's own CI and managed server
run 0.2.23), so the hub can upgrade Tiled within 0.2.x without a new F2W image.

## What you add to the hub compose

`compose.f2w.yaml` has everything:

| Piece | What it is |
|---|---|
| service `f2w` | image `${F2W_IMAGE:-f2w:als-hub-dev}`, built from `${F2W_SRC}` (target `als-hub-dev`) until a ghcr tag exists; compose profile `f2w` (starts only when asked) |
| service `f2w-secret-init` | one-shot (profile `f2w-setup`): writes the Tiled writer key into the `f2w-secrets` volume as uid 10001, mode 0400 |
| volumes `f2w-state`, `f2w-library`, `f2w-secrets` | persistent state, the paper library and the writer key (named volumes) |
| networks `tiled`, `observability`, `web` | all already exist in the hub compose; redeclared without a literal `name:` so they merge with the project's |
| Traefik labels | `(Host(\`localhost\`) \|\| Host(\`hub.localhost\`)) && PathPrefix(\`/fair2wise\`)` on entrypoint `web`, priority 200, port 8080 |

Either copy those blocks into `docker-compose.yaml`, or keep the file beside it:

```sh
docker compose -f docker-compose.yaml -f compose.f2w.yaml --profile f2w --profile observe up -d
```

### Build the image

Compose builds it from a FAIR2WISE checkout (`F2W_SRC`); by hand (the Mac Studio is arm64):

```sh
docker build --platform linux/arm64 --target als-hub-dev \
  --build-arg GIT_COMMIT="$(git rev-parse HEAD)" -t f2w:als-hub-dev .
```

`GIT_COMMIT` becomes the `f2w.code_commit` resource attribute on every trace. One build is about 10 GB of image plus
20 GB of build cache. After a release, set `F2W_IMAGE=ghcr.io/fair2wise/fair2wise@sha256:<index digest of
:als-hub-dev>` instead.

### Tiled setup (once)

F2W writes with its own service principal and reads back under the tag `fair2wise-kg`. The hub-side
`scripts/f2w_tiled_setup.sh` (dev only; it signs in as the dictionary `admin`) creates the principal and its API key,
pipes the key into `f2w-secret-init`, and compiles `fair2wise-kg` together with the hub's own
`tags/sample_tag_definitions.yaml` (a Tiled 0.2.21 compile deletes every definition it is not given). Without the
`tiled-data:/storage` volume a recreate of `tiled` drops the principal, the key and the tag.

### Start and open it

```sh
export CBORG_API_KEY=...                      # host environment; the file never contains a key
OTEL_ENABLED=true docker compose --profile f2w --profile observe up -d
```

* F2W: <http://localhost:8000/fair2wise/> (also `hub.localhost:8000`; the UI and API live under `/fair2wise/`,
  health is `/fair2wise/api/health`, probes `/fair2wise/api/livez` and `/readyz`).
* Jaeger: <http://127.0.0.1:16686>, search service **`f2w`**.

**F2W has no sign-in in this image.** Every caller is "the operator" and can read raw chat traces and publish under
the `fair2wise-kg` tag. Keep it reachable only through Traefik on `127.0.0.1` (the file publishes no port, joins only
`tiled`, `observability` and `web`, and has no public router rule). Do not widen that.

## Environment variables

| Variable | Set by the file | Meaning |
|---|---|---|
| `F2W_OTEL_ENABLED` | `${F2W_OTEL_ENABLED:-${OTEL_ENABLED:-false}}` | tracing switch (default off; nothing is exported and nothing changes); the hub's `OTEL_ENABLED` turns it on |
| `F2W_METRICS_ENABLED` | `${F2W_METRICS_ENABLED:-${OTEL_ENABLED:-false}}` | OTLP metrics switch, same default |
| `OTEL_SERVICE_NAME` | `${F2W_OTEL_SERVICE_NAME:-f2w}` | the service name shown in Jaeger |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | `${OTEL_EXPORTER_OTLP_ENDPOINT:-http://otel-collector:4318}` | OTLP/HTTP base URL; F2W posts to `<base>/v1/traces` |
| `F2W_TILED_URL` | `http://tiled:8000` | the hub's Tiled (external to the image) |
| `F2W_TILED_WRITER_SECRET_FILE` | `/run/f2w-secrets/tiled_writer` | the writer key; must be owned by uid 10001 and not group/world readable |
| `F2W_TILED_ACCESS_TAGS` | `fair2wise-kg` | the access tag every published node carries |
| `CBORG_API_KEY` | from the host | model key; never written to a file |
| `F2W_GATEWAY` | `off` | the API process serves the UI itself, no nginx |
| `F2W_OTEL_TRACE_FUNCTIONS` (commented) | unset | extra functions to trace by name; **leave unset** for the built-in list (an empty value turns function tracing off) |
| `F2W_OTEL_TRACE_MODULES`, `F2W_OTEL_MIN_SPAN_MS` (commented) | unset | prefix tracing and noise floor (see `mkdocs/docs/observability.md`) |

The container is hardened as the hub's other services should be: `read_only: true`, `cap_drop: [ALL]`,
`no-new-privileges`, `user: 10001:10001`; tmpfs on `/tmp` (up to 4 GiB; Docling renders PDF pages there),
`/run/fair2wise` and `/var/lib/fair2wise/cache`. No other path is written (the image documents every one of them).
A new named volume takes the ownership of the image's directory (uid 10001); if you reuse an old volume owned by
root, `chown 10001:10001` it once.

## How traces flow

```
f2w container ──OTLP/HTTP :4318──▶ otel-collector ──OTLP──▶ jaeger  (UI 127.0.0.1:16686)
 (api + worker                          │
  processes, one                        └─ spanmetrics ─▶ prometheus ─▶ grafana   (optional, below)
  service name f2w)
```

F2W never talks to Jaeger directly; it only needs `otel-collector:4318` on the `observability` network. Spans
are queued in memory and exported in batches by a background thread: if the collector is down, F2W logs one
warning, drops the spans, and keeps serving (no request waits for tracing).

One request is one trace: the `POST /chat` request span, the F2W functions it calls (retrieval, judge, leeway,
general answer), every model call and HTTP call as child spans, and, for jobs (extraction, publication), the
worker's `job.run` and `job.stage` spans in the same trace (the API stores the trace context with the job).
The JSON chat trace file (`F2W_TRACE_ENABLED`, on in this image) records the same trace id as `otel_trace_id`, and
every traced response carries it in the `X-F2W-Trace-Id` header.

## What to look for in Jaeger

Service **`f2w`** (process tags: `f2w.profile=als-hub-dev`, `f2w.process=api|worker`, `f2w.code_commit`). Example operations:

| Operation | What it shows |
|---|---|
| `POST /chat` | the whole chat turn (server span with route, status code, duration) |
| `f2w_agent.api.AgentPipelineService.ask` | the turn handler, with the stages below nested under it |
| `f2w_agent.retrieval_agent.RetrievalAgent.query` | KG retrieval plus the sufficiency judge |
| `llm.call KG-RAG-judge`, `llm.call KG-RAG-leeway`, `llm.call general-answer` | one span per model call: `gen_ai.request.model`, latency, prompt/response sizes in characters, status |
| `HTTP POST` | outgoing calls (`server.address`, `http.response.status_code`; never a path or query) |
| `f2w_agent.corpus_union.ChatCorpusUnion.refresh` | loading knowledge graphs for chat |
| `job.run`, `job.stage` (`f2w.stage`), `jobs.publication.Publication._import` ... | worker side of extraction and publication jobs |

Errors are red (status `ERROR`, `error.type` = exception class). Prompts, retrieved passages, document text, keys
and e-mail addresses are never recorded (see `docs/adr/content-disclosure.md`, enforced by a filter and tests).

## `config/otel/collector.yaml`: nothing is required

The collector already accepts OTLP/HTTP on 4318 and forwards traces to Jaeger, so F2W traces arrive with no
change. Optional: if you want F2W in Prometheus and Grafana by service name and your collector does not yet
derive span metrics, add the `spanmetrics` connector (it ships in contrib 0.120.0) and feed it from the traces
pipeline. A sketch to adapt (names of your exporters will differ; not run here):

```yaml
connectors:
  spanmetrics:
    histogram:
      explicit:
        buckets: [10ms, 50ms, 100ms, 500ms, 1s, 5s, 30s]
    dimensions:
      - name: http.route
      - name: f2w.stage
service:
  pipelines:
    traces:
      receivers: [otlp]
      exporters: [otlp/jaeger, spanmetrics]      # add spanmetrics next to your Jaeger exporter
    metrics/spanmetrics:
      receivers: [spanmetrics]
      exporters: [prometheus]                    # whatever your Prometheus exporter is called
```

If your pipeline already has a `spanmetrics` connector, F2W shows up automatically with `service_name="f2w"`.

## Troubleshooting

* No `f2w` service in Jaeger: check `docker compose logs f2w | grep -i tracing` (it logs `tracing on: service=f2w endpoint=...`
  at start). If it says `tracing requested but not started`, the exporter package is missing from the image.
* `trace export to ... failed` in the F2W log (once): the endpoint is wrong or the collector is down; check
  `OTEL_EXPORTER_OTLP_ENDPOINT` and that both containers are on the `observability` network.
* 404 from Traefik on every F2W path: the hub's Traefik watches the network `als_computing_hub_web`, which is
  the project name plus `_web`. From a checkout in a directory with another name (a git worktree, say), set
  `COMPOSE_PROJECT_NAME=als_computing_hub`.
* `/` shows the hub, not F2W: F2W lives under `/fair2wise/` (the hub owns `/`).
* Publication refused with a key error: run the hub's `scripts/f2w_tiled_setup.sh` (or `--rotate`) so `f2w-secrets` holds a key.
* HTTP proxies on the host: the F2W container adds a non-public collector name (`otel-collector`) to `NO_PROXY`
  by itself when tracing is on.
