# The Library at 10,000+ papers (v0.1.6)

How to load a large local paper collection into the Library and build a KG with citation links on a single-node
deployment. Everything here runs on the `:local` profile.

## 1. Settings

| Variable | Default | Meaning |
|---|---|---|
| `F2W_LIBRARY_MAX_PAPERS` | `100000` | Most PDFs the catalog takes in (`0`: no limit). Past it the listing says `truncated: true` and pruning pauses. Before 0.1.6 this was a fixed 5,000. |
| `F2W_LIBRARY_REFRESH_SECONDS` | `30` | A listing walks the library folder at most this often; in between it answers from the catalog. |

Each walk compares the folder with the catalog by size and modification time, and hashes only new or changed files.
A listing spends at most about 5 s hashing; anything left is hashed in the background, and the answer says
`refreshing: true` and `unhashed: <n>` until it is done. The folder browser keeps its own limit of 5,000 entries.

## 2. Listing in pages

`GET /v1/library/papers` takes `offset`, `limit` (at most 5,000), `category` and `q` (a search over path, title and
DOI). A paged answer adds `offset`, `limit`, `next_offset` (`null` after the last page), `refreshing` and `unhashed`;
`total` counts the matches. Without `limit` the route returns every paper in the old shape, which the Library tab
still uses. At 10,500 papers the unpaged list takes about 0.1 s to build and is about 6 MB of JSON; at 20,000 it is
about 12 MB.

## 3. Bulk import: `f2w-library-import`

```sh
f2w-library-import --category rsoxs --source /data/incoming
f2w-library-import --apply --category rsoxs --source /data/incoming --workers 8
```

The first command is a dry run: it hashes the files and counts what would be imported. `--apply` gives each PDF what an
upload gets:

* sha256 dedupe across the whole library (any category) and inside the source folder;
* a copy in `<category>/<year>/`, the year read locally (file name, first pages, PDF Info; `unknown` otherwise);
* a catalog row with the title, DOI and page count read from the PDF (no network);
* a row in `<category>/manifest.json` (`source: "import"`), written in batches of 200.

The source folder is only read. Re-running is safe: imported files count as `duplicate_in_library`, and a paper whose
manifest row is missing (a run stopped between the copy and the manifest write) gets it back (`manifest_restored`).
`--limit N` imports at most N new papers; run again for the rest. The command takes the library and working directory
from `F2W_LIBRARY_DIR` and `F2W_WORKDIR` (or the image profile under `kubectl exec`), so the running app sees the papers
at its next listing. The JSON report holds counts and source-relative paths, never titles.

Papers copied into the library folder by hand are catalogued by the next listing but stay `pending` (no local title
or DOI). `f2w-library-import --probe-pending` reads them all at once.

## 4. Metadata: `f2w-library-backfill`

```sh
f2w-library-backfill --apply --repair --category rsoxs --delay 1
```

For every manifest row with a DOI or an arXiv id, this fills missing authors and abstracts (with `--repair`, also a junk
title, the venue and the year) from OpenAlex and arXiv. At scale:

* manifests are written in batches of 25 rows, and the batch in hand is written also on Ctrl-C or `SIGTERM`;
* a row the registry had nothing for is stamped `metadata_backfill: {"outcome", "checked", "repair"}` and skipped by
  the next run (`already_checked`); `--recheck` asks again. A row that failed (timeout, HTTP error) is asked again;
* `--delay` is slept between every two rows asked; `--limit N` asks at most N rows;
* progress goes to stderr as one JSON line every 50 rows (`--quiet` turns it off).

So a run over thousands of rows can be stopped and started again with the same command; nothing is asked twice.
Rows without a DOI or an arXiv id are counted as `unfillable` and left as they are.

## 5. Citations in a KG bundle

Each `library_extract` run reads the reference list of every paper it extracts, and of every earlier paper of the
bundle that has none yet, from the PDF's own text (no model, no network), into the bundle's `references.json`. Every
KG rebuild then adds:

* a `Publication` node per bundle paper that cites or is cited (`in_bundle: true`);
* a `Publication` node per cited work: `in_library: true` with `library_relpath` when the library holds its DOI, else
  `reference_only: true` with the DOI or arXiv id and the title read from the reference;
* a `rel:cites` edge per citation, with the reference text as evidence (`via: "reference_text"`).

A reference with neither a DOI nor an arXiv id is kept in `references.json` and counted (`title_only`,
`unidentified`) but makes no node. The manifest's `references` block sits next to `passages` (supporting-text
coverage):

| Field | Meaning |
|---|---|
| `completeness` | share of the bundle's papers whose reference list was found |
| `identified` | share of the found references with a DOI or an arXiv id (these become `rel:cites` edges) |
| `resolved` | share of the identified references the library holds |
| `no_section`, `unreadable`, `not_read` | papers without a findable list, unreadable PDFs, papers not read yet |

## 6. Relation direction on shipped schemas

From 0.1.6, `library_extract` on a shipped schema (`rsoxs_schema@0.3.1`, ...) stores a relation that is invalid as
written but valid reversed the right way round, verified. The prompt and every other rule are unchanged. For a
bundle built before, start the repair with the direction fix:

```sh
curl -X POST .../v1/library/kgs/<name>/relations -H 'content-type: application/json' -d '{"mode": "direction"}'
```

Without `"mode": "direction"` a shipped-schema bundle is refused (`not_user_schema`) as before; the Library tab does
not send the field yet. One previous generation of `terms.json` and `kg.json` is kept in the bundle's `previous/`.

## 7. Tests

The tests in `tests/library/test_library_scale_10k.py` run in the ordinary unit suite (about 25 s) with 10,500
generated PDFs: the catalog past the old cap, paging the whole catalog, filters, refresh without rehashing,
background hashing, bulk import and its rerun, and a backfill over 10,500 rows that is interrupted and resumed.
