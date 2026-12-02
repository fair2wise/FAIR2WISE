# CI: what runs on a push, and what runs elsewhere

## Releasing: merge, wait, create the release

1. Merge the pull request into `main`. The push builds, checks and publishes the three images for both platforms and moves `:local`, `:als-dev` and `:als-prod`, with no approval step (`publish-image.yml`).
2. Wait for that run to be green. Nothing else is built or pushed anywhere.
3. Create the GitHub release with a new tag `vX.Y.Z` on that merge commit. The tag run re-tags the published digests as `vX.Y.Z-<variant>`, registry-side, no build, no approval.
4. A tag on a commit that was never published fails with the fix in its message: merge first, then tag the merge commit.
5. Re-running the tag run is safe: release tags already on the right digests are accepted; one on another digest refuses.

What still stops a bad release: the required checks on the pull request, the image checks and the after-load verify
inside the publish run, and the repository variable `O06_APPROVED` (anything but `true` stops publishing). To roll
`:als-prod` back: Actions → "Publish images and move channels (O06)" → Run workflow with variant `als-prod`, the previous
published digest (from that run's `release-publication` artifact, or `sha-<older commit>-als-prod`), rollback `true` and
a reason; the same dispatch moves `:local` and `:als-dev`.

Commits land directly on `forge_merge`, so a red run there is the signal. The push path is
therefore kept to lint, type checks and unit tests, and aims at **under 5 minutes** wall
clock. Everything slow runs nightly, on dispatch, or on request.

## On every push (and pull request) to `forge_merge`, and every pull request into `main`

`.github/workflows/forge-merge-ci.yml`, workflow `forge_merge validation`. A newer push to the
same ref cancels the older run (`concurrency: ${{ github.workflow }}-${{ github.ref }}`).

| Job | What it checks | Measured cost |
|---|---|---|
| `guard` | no `.env`, frozen UI tree (`FROZEN_UI_TREE`), which job groups the change needs | about 15 s |
| `python-quality` | ruff, isort, `mypy --strict`, docstring-style gate | about 1 min (mypy 35 to 45 s) |
| `import-closure` | flake8 syntax/undefined names and pyflakes against the recorded sets, legacy entrypoints | about 45 s |
| `python-contracts` | `tests/contracts` (also inside the shards) | about 45 s |
| `python-baseline-suite` x3 | the not-slow unit suite, three shards, known-failure gate | 110 to 150 s per shard on 4 workers |
| `frontend` x2 | Vitest and `vite build` for both base paths | about 90 s |
| `docs-build` | `mkdocs build --strict` | about 15 s |

A pull request into `main` (release 1) runs the same workflow with every job, including the four that otherwise need
`[ci full]`, because a pull request event carries no head commit message to read: the base branch decides instead
(`github.event_name == 'pull_request' && github.base_ref == 'main'`). Pushes to `forge_merge` are unchanged. The nightly
slow suite stays nightly and dispatch only. `build-app.yml` also runs on that pull request (its legacy test job, the image
static tests and both image builds, nothing published); when its legacy job fails it prints the failing test names as
annotations, because the job log needs a login to read.

The sharding is `scripts/ci/pytest_shard.py` (`F2W_SHARD=i/3`, `crc32(test id) % 3`): every test runs
in exactly one shard. The whole not-slow suite is about 340 s on 4 workers in one job, which is why it is
split.

Path filters (`scripts/ci/changed_paths.py`, output of `guard`): a change that only touches Markdown or
`mkdocs/` skips the Python and frontend jobs; a change that only touches `ui/` skips the Python jobs; a Python-only
change skips the frontend jobs. An unknown base commit, dispatch and schedule run everything. The
frozen-UI guard always runs.

## Not on a push

| Moved out of the push path | Runs now | Local command |
|---|---|---|
| Tiled-backed suites (`python-tiled-suites`): every test marked `tiled` (about 470, applied by `tests/conftest.py`), three shards; the unit shards deselect them | nightly, dispatch, commit message containing `[ci full]` | `pixi run -e dev test` with `F2W_TILED_PYTHON` set, see [Testing](testing.md) |
| Playwright mocked-backend suite (`playwright-mocked`) | same | `cd ui && npx playwright test` |
| Real-backend browser smoke over a generated library (`playwright-library-live`) | same | `ui/node_modules/.bin/playwright test -c tests/e2e/live_backend/library/playwright.library.config.ts` with `F2W_LIVE_PYTHON` and `F2W_LIVE_ARTIFACTS` set (see Testing) |
| Coverage (was serial inside `python-quality`, 28 min; report only) | `python-nightly-full`: nightly, dispatch, `[ci full]` (not on pull requests into main, where it was the 17-minute critical path) | `pytest -n auto --cov` |
| Docling model download and the tests that need the weights (`-m docling`, 15 tests) | `python-docling` ("Docling tests (path-filtered)") on every pull request into main and, path-filtered, on `forge_merge` pushes and PRs; `python-nightly-full` on nightly, dispatch and `[ci full]` | `python scripts/fetch_docling_models.py --dest <dir>`, then `F2W_DOCLING_ARTIFACTS_PATH=<dir> pytest` |
| Image builds, all three variants, amd64 and arm64 (`build-app.yml`: `build-candidates`, about 8 min, plus `image-static-tests`) on every `forge_merge` push and PR | `workflow_dispatch` of `build-app.yml` with ref `forge_merge`; push to `main` and `v*` tags (inside `publish-image.yml`, unchanged) | local build per `docker/profiles/README.md` |
| `image-static-tests` (`tests/images`, `tests/ci`) on `forge_merge` | inside the sharded unit suite on every push | `pytest tests/images tests/ci` |
| Full-size scale tests (`python-slow-suite`, unchanged) | nightly, dispatch | `pixi run -e dev test-slow` |

!!! warning "The nightly cron only fires from the default branch"

    GitHub runs `schedule` triggers from the workflow file on the default branch (`main`). `forge-merge-ci.yml`
    is not on `main`, so the cron does not fire until it is merged there. Until then use `workflow_dispatch`
    or put `[ci full]` in a commit message.

Pixi installs measured 8 to 15 s per job, so no pixi environment cache is used (restoring a multi-GB
cache would cost more than the install). npm is cached by `actions/setup-node`.

`publish-image.yml` is unchanged: its gate (`O06_APPROVED`, protected ref, the `ghcr-publish` and
`ghcr-als-prod` environments) still decides every publication.

## Before you push

`scripts/ci/push_gate.sh` runs the push-path jobs against the committed tree (`git archive HEAD`, a clean
environment, like CI): `tests/contracts`, the quality gate (ruff, isort, mypy, docstring style), the flake8
baselines and the three unit shards with the known-failure comparison. `--ui` adds the Vitest suite and both vite
builds, `--docs` the strict MkDocs build, `--only contracts|quality|lint|shards` runs one group. Uncommitted
changes are not tested.

Checklist for anyone (person or agent) pushing a change under `app/`, `tests/`, `ui/` or `scripts/`:

1. Commit, then run `scripts/ci/push_gate.sh` (at least `--only contracts` and `--only quality`; the full run
   before the last push of a series). A file under `ui/` or `tests/` that only mentions "Splash" in a comment or a
   fixture still has to be listed in `docs/migration/reviews/H8/splash_retirement.md`
   (`tests/contracts/legacy_ui/test_splash_retirement.py`); a UI change also needs `--ui`.
2. A change under `ui/` re-pins `FROZEN_UI_TREE` (workflow) and the short pin in `docs/migration/demo/GITHUB_READINESS.md`.
3. Playwright is not on the push path: run the specs you touched with `cd ui && npx playwright test <files>`.

What the script does not cover: the frozen-UI hash guard and changed-path filter, the `[ci full]` jobs (Tiled
suites, Playwright, Docling, coverage, slow tests), the import check of the legacy entrypoints, and any
macOS-versus-Linux difference. Run it with the pixi `dev` environment (the default when `.pixi/envs/dev` exists):
a venv without the OTLP exporter package makes mypy report two `import-not-found` errors that CI does not see. Tiled-backed tests skip locally unless `F2W_TILED_PYTHON` is set.

## Known flaky tests

| Test | Symptom | Seen on | Status |
|---|---|---|---|
| Vitest `GraphMockupLarge.test.tsx`, "Show more steps 300 → 1,000 → 2,000" | timeout | red once on commit `5407976` (the `fair2wise`-prefix leg); green on later UI runs | open; cause believed to be load-dependent timing; no fix applied |
| `tests/images/test_images_supervisor.py::test_optional_child_is_restarted_with_backoff_then_marked_failed` | `assert 'running' == 'failed'` (a restart-backoff timing assertion) | red once in a local shard 3 run on `d7640ae` while shards 1 and 2 were running in parallel; 4 reruns on the same code (alone, and under `-n 4`) passed | open; timing under machine load, no fix applied |

Rerun a red leg once before treating it as a regression, and add a row here for any other test that fails once
and passes on the same code.

## Residual risk

A push to `forge_merge` is not proven against a real Tiled server, a real browser, the Docling weights or a
Docker build until the nightly, a dispatch or a `[ci full]` commit runs them (the nightly cron does not fire
until the workflow is on `main`). The common regressions are caught on the push path: Python tests that do not
need a Tiled server (the Tiled-backed tests skip), lint and types, and Vitest. Docs-only commits skip the Python
tests, so a Markdown file that a test pins is only caught by the next code push. Dockerfile and `docker/` changes are
covered on the push path by the static tests only; dispatch `build-app.yml` before a release.

## Docs deploy (push to `main` only)

`.github/workflows/docs-deploy.yml`, workflow `Deploy docs to GitHub Pages`: strict MkDocs build, then
`mkdocs gh-deploy` to the `gh-pages` branch with the job token (`contents: write`, the only write scope in any
workflow). It used to be a job of `build-app.yml`; it moved out because `publish-image.yml` calls `build-app.yml`
with `contents: read`, and a called workflow may not ask for more than its caller grants: the first release's
publish run failed at parse time on that. `tests/ci/test_workflows.py` now checks every reusable-workflow call
against the caller's permissions. The deploy no longer waits for the legacy test job (a separate workflow cannot
depend on another without `workflow_run`, which the rules forbid); the branch ruleset on `main` is what keeps
untested commits off `main`.

## Publish path: the merge push builds and publishes, the tag re-tags

Images are built and pushed only by the push to `main` that contains a commit (`gate` → `candidate` → `publish` →
`publish-als-prod`). A `vX.Y.Z` tag runs `gate` → `release-tag`: it requires the tagged commit's `sha-<commit>-<variant>`
index and per-platform tags to exist and agree, then creates `vX.Y.Z-<variant>` as a registry re-tag of each index
digest (`scripts/ci/release_tag.py`). Nothing is rebuilt: a rebuild is not byte-identical and would meet the
immutability refusal, which stays as the guard of the merge-push path. GitHub environments: neither `ghcr-publish` nor
`ghcr-als-prod` has a required reviewer (decided 2026-12-01).

## Publish path: what the after-load verify checks

`publish-image.yml` loads each platform's tested archive on the amd64 publish runner and verifies the loaded images
against that platform's release manifest: found by tag, same rootfs layers, same labels (profile, revision and the rest
the build recorded). The daemon's image id is reported, not required: the v0.1.1 run refused the arm64 `als-dev`
image because the publish runner's daemon gave it another id than the arm64 build runner had recorded, with layers and
labels unchanged. On any refusal the job uploads `publish-diagnostics` (the loaded inspect output per platform, the
manifests, the daemon's version and storage driver).
`tests/ci/test_publish_dry_run.py` runs the real step scripts of the `publish` and `publish-als-prod` jobs against a fake
daemon and registry (`tests/ci/dryrun/bin`): both id forms, both load orders, login before the first push, the immutable
tags, the index, the semver tags, the three channel moves, and the diagnostics step on a refused archive. It needs a git
checkout, so it runs in CI and in the worktree, not in the gate's archive export. GHCR itself is not covered.

