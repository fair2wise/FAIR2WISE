# Library tab and Harvester

The **Library** tab (left sidebar) manages the reference PDFs of the papers folder: what is there, adding to it, checking titles and DOIs, indexing it for question answering, and finding new papers for a topic. It exists only on the `:local` image. On an ALS image the library routes answer 404 and the tab is hidden.

The tab has two panels, switched by the **Papers** / **Harvester** tab strip.

## Papers

- **Categories.** The top-level folders of the papers folder are categories (`rsoxs`, `tomo`, ...). Files directly in the root show as *Uncategorized*. The folder filter above the table (`All`, then one button per category with its count) narrows the table; the table has a *Folder* column whose tooltip shows the full path (for example `rsoxs/2013/x.pdf`).
- **Upload.** Drop PDFs on the drop zone (or press Enter on it to browse). The **Upload to** control chooses the destination: the library root, an existing category, or **New category…** (letters, digits, `_`, `-`; the category folder is created on first use).
- **Filed by year.** Inside a category a paper is stored as `<category>/<year>/<file>.pdf`. The year is read locally, with no network: a year in the file name (publisher downloads are named `Journal - 2016 - Author - Title.pdf`), then the received/published/copyright years printed on the first pages, then the PDF creation date. If none is found the paper goes to `<category>/unknown/`. Papers uploaded to the root are not filed by year.
- **Manifest.** Each category keeps a `manifest.json` (the same file the harvest scripts maintain). An upload into a category appends a row (`source: upload`, `pdf_path: papers/<category>/<year>/<file>.pdf`, DOI, title, year, `pdf_sha256`, `ingestion.status: pending`). An existing manifest is only appended to; one that cannot be parsed is left untouched and the upload reports why.
- **Authors and abstract.** A row also carries `authors` (display names, at most 100, no e-mail addresses) and `abstract` (at most 4000 characters) when a source gave them: the Harvester stores what OpenAlex or arXiv returned for the paper, and **Verify** stores them from the OpenAlex work it matched, filling only empty fields. A paper whose row has none shows "not stored" in the list; they are kept in the manifest only (never in logs, traces or job messages). Papers harvested earlier are filled by the `f2w-library-backfill` command (see below).
- **Publication record.** The manifest row (and, for a harvested paper, the library catalog) holds the title, authors, year, DOI and `venue` (the journal or repository the registry names) the registry gave; for a harvested paper the registry title replaces what the PDF's own Info field said. **The library record is the source of truth for publication metadata:** extraction stores it on the terms (the PDF's fields only fill what it lacks, and a file path, an `f2w://` URI, a file name, an account or scanner name or a postal address is never used as a title or author), and **Find supporting text** sets it on the terms of an existing KG, per paper, reporting how many terms it corrected. Repair the records already in the library with `f2w-library-backfill --apply --repair`: a missing or junk title is replaced by the registry's and a missing venue and year are filled; authors and abstracts that exist are never replaced (a dry run asks nothing).
- **Duplicates.** A PDF whose sha256 is already in the library writes nothing; the toast names the existing path.
- **Verify** checks one paper's title and DOI against OpenAlex (cached by sha256). **Verify all** and **Index for QA** run as background jobs with a status line; indexing makes the papers searchable in Source RAG. Verification never moves a file.

## Harvester

The Harvester finds new papers for a topic and files them into a category.

1. **Form.** *Topic* (up to 200 characters; quote a phrase to keep it whole), *Category* (an existing folder or a new one; the root is not offered), *Schema to record with the run*, *Sources* (arXiv, OpenAlex), and *Max downloads* (1 to 200, default 20). The schema is recorded with the run so Extraction can default to it; it does not change the search or the ranking. User schemas are listed under "Your schemas (user schema)", and **Create or edit a schema** opens the [schema panel](ui-extraction.md#schema-panel-create-edit-and-try-a-schema) (local server only).
2. **Search and ranking.** The job searches each chosen source and merges duplicates by DOI or arXiv id. Each paper is scored against the topic words: **A** when every word appears in the title or abstract and at least half in the title, **B** when at least 60 % appear, **C** otherwise. Papers already in the library (same DOI) are skipped.
3. **Downloads.** Tier A, then B, in score order: the open-access PDF is fetched (every redirect checked against the network policy, size and time limits, `%PDF-` check) and filed like an upload, with the registry's year, title and DOI. Tier C is never downloaded. The run stops downloading at *Max downloads*.
4. **Needs a PDF.** A paper the harvester could not file waits in the **Needs a PDF (N left)** list, best tier and score first: *paywalled* (not open access), *blocked by network policy* and *failed* (open access, the fetch failed). Each has **Open at publisher**, a drop slot and **Dismiss**; see [Finishing papers by hand](#finishing-papers-by-hand-the-manual-pdf-flow) below.
5. **Run view.** Progress, a live log, **Cancel**, and a results table with the status of every candidate: *downloaded*, *in library*, *paywalled*, *blocked*, *filed*, *failed*, *skipped*, *dismissed* (the first three that need a PDF by hand are in the Needs a PDF list). Past runs are listed and can be reopened; a run still in progress is re-attached after a page reload. The page follows the run by short polling (the job state and `GET /v1/jobs/{id}/logs?after=<seq>`, about every 2 s, slower when idle or after errors), not by a long-lived stream, so a proxy that cuts idle connections cannot break it. Polling pauses while the tab or the browser page is hidden and resumes, from the last line seen, when it is shown again. **Refusals by the egress proxy are named, not repeated.** A lookup or download the proxy refuses is logged as *blocked* with the host (never as a bare `JSONFetchError`); the first refusal of a host in a run is logged once with the paper it came from and the host is not asked again for the rest of that run (https and plain http are counted separately); the run ends with one line per refused host that says how many later requests were not made, and the job summary carries `refused_hosts`. When an `http://` link fails over https and as listed, the log says plainly that both forms were blocked and why each was.

OpenAlex is searched with `OPENALEX_API_KEY` when the server environment has one. Without a key it is still searched, unauthenticated and at a reduced rate (about one request per second, one request per search, the contact address sent when one is configured); the Harvester panel shows "running without a key, reduced rate" next to OpenAlex and the job log starts the OpenAlex stage with a line saying so. If OpenAlex answers that the unauthenticated search is rate limited, OpenAlex is skipped for that run with a plain log line ("add OPENALEX_API_KEY") and arXiv results still count. Library metadata verify and backfill still require the key. After the searches the log carries one `search summary` line in plain words: what each source returned or why it could not be searched, how many results the merge dropped (no title, duplicates) and how many distinct papers remain. A search that found nothing says whether that is an empty answer or a source that never ran.

**A source that fails is an error, never "0 found".** Each source's answer is stored with the run (`source_status`: `ok`, `error` or `rate_limited`, how many results, a plain-words reason without URLs or keys) and shown under the run in the Runs list ("OpenAlex could not be searched: OpenAlex refused the request (HTTP 401): API key not found. Get a free key at …", the server's own `message`, one line, at most 300 characters). The log line is an error, and a run that found nothing while a source failed ends as a failed run with the reasons. OpenAlex documents its key only as the `api_key` query parameter; it answers a key it does not know, also one sent as a bearer header, with HTTP 401 "Invalid or missing API key" (a key that was just created may need the activation link in OpenAlex's e-mail first).

**Where a run's log is.** Choosing a run in the Runs list shows its log under the papers ("Run log", read by cursor from `GET /v1/jobs/<run id>/logs`; a run in progress shows its live log above the form). The same lines are in the job-log file `<workdir>/operations/job-logs/<run id>.log` (mode 0600, scrubbed). They are job-store records, not container output, so a search of the pod log for "openalex" or "harvest" finds nothing.

**Contact address.** `OPENALEX_EMAIL` is read (a placeholder such as `you@example.com` is dropped) and sent as the OpenAlex `mailto`, with or without a key; OpenAlex says it does not raise the keyless budget. `CORE_API_KEY` is used only by the legacy `harvest_rsoxs` command-line harvester (CORE.ac.uk open-access lookup by DOI); the Harvester page does not use CORE.

## Backfill authors and abstracts

Papers harvested before the manifest stored authors and abstracts show "not stored" for them. `f2w-library-backfill` fills them from OpenAlex (rows with a DOI) or arXiv (rows with an arXiv id), changing only empty fields of `<category>/manifest.json` (never a stored value) and writing each manifest atomically inside the library directory. It never runs at startup. Rows without a DOI or arXiv id are reported as `unfillable`; nothing is guessed from a title.

```
f2w-library-backfill                         # dry run (default): no network, nothing written; counts what --apply would ask
f2w-library-backfill --apply --limit 50      # fetch and write at most 50 rows; rerun to continue (filled rows are skipped)
f2w-library-backfill --apply --category rsoxs --delay 2
```

In the pilot pod: `kubectl -n <namespace> exec deploy/<f2w-deployment> -- f2w-library-backfill --apply --limit 200` (a bare `exec` does not carry what the image supervisor gives the app, so the command reads `F2W_LIBRARY_DIR` from the image profile `/etc/fair2wise/profile.json`, as `f2w-doctor` does, when the process does not have it; `OPENALEX_API_KEY` comes from the container's own environment; `--library-dir` overrides the directory; no URL is logged). Run the dry run first.

- **Egress (with `--apply` only):** `api.openalex.org` (key sent as an `Authorization` header) and `export.arxiv.org` (one request per 3 seconds), through the same hardened fetch helpers and `F2W_SAFE_FETCH_TRUST_PROXY` setting as the Harvester. No other host.
- **Output:** a JSON report with counts (`updated`, `not_found`, `no_data`, `failed`, `unfillable`, `already_filled`, `deferred`, `would_fetch`), `failed_codes` (for example `openalex_http_500`, `openalex_unreachable`, `arxiv_unreachable`) and library-relative PDF paths. Authors, abstracts and titles are never printed or logged. Exit status 1 means it stopped early (`openalex_no_key`, `openalex_quota`) or the directory is unusable; completed rows are kept.
- **After it runs** the Library list shows the new values on the next refresh (the metadata reader notices the changed manifest file).

## API

| Call | Purpose |
|---|---|
| `GET /v1/library`, `GET /v1/library/papers` | status and the papers (each with `folder`, `relpath`) |
| `POST /v1/library/papers?folder=<category>` | upload one PDF (multipart `file`) |
| `POST /v1/library/papers/{id}/verify` | verify one paper |
| `POST /v1/jobs` kind `library_verify`, `library_index`, `library_harvest` | background jobs (`inputs.params`, with a `nonce` to re-run) |
| `POST /v1/library/kgs/{name}/passages` (V99) | Extract page, Existing KG picker, **Find supporting text**: starts the `library_passages` job (finds supporting text for a KG's terms from its source papers; no model), answers a job handle; progress and cancel on the ordinary job routes |
| `GET /v1/library/harvest/runs`, `.../runs/{id}/candidates` | Harvester results (a run is named by its job id, `job-` and 24 hex digits; candidate ids are bare hex) |
| `POST /v1/library/harvest/candidates/{id}/pdf` (`?confirm=true`, `?to=<candidate id>`), `.../undo`, `.../dismiss` | offer a PDF for a paper that needs one by hand (paywalled, blocked or failed), undo a filing, dismiss it |
| `POST /v1/library/harvest/runs/{run_id}/pdf` | the multi-file drop: match one PDF to an open paper of the run (one file per request) |

The full route table with capabilities is in `docs/migration/api/README.md`. All of these need the local-operator `library.*` capabilities.

To turn a harvested and extracted KG into a published graph, continue with [The `:local` image, end to end](local-image.md).

## Finishing papers by hand (the manual PDF flow)

For a paper the server cannot fetch you open it with your own access, save the PDF and drop it on the row. The server files it as if you had uploaded it, after checking that it is the right paper. The design and its decisions are in [Design: manual PDF flow](design-manual-pdf-flow.md) (status: implemented).

**Which papers.** Three statuses get the flow: *paywalled* (OpenAlex lists no open-access copy), *blocked by network policy* (open access, but this deployment refused the host) and *failed* (open access, the fetch failed). They are listed under **Needs a PDF (N left)**, ordered tier then score, with one line saying why. After a paper is filed or dismissed, keyboard focus moves to the next one.

**Open at publisher.** A link that opens `https://doi.org/<doi>` (or the landing page when there is no DOI) in a new tab with `rel="noopener noreferrer"`. Your browser makes that request, so your login, VPN or campus network applies. The server never fetches paywalled content, and it never sees or stores your credentials, cookies or session: the only thing that reaches it is the file you choose to upload. If the operator set `F2W_LIBRARY_PROXY_PREFIX` (the institutional library proxy, the `login?url=` form, for example `https://ezproxy.example.edu/login?url=`; see [Configuration](configuration.md)), the link is that prefix followed by the full target URL. The server only builds this string (`open_url` on each candidate); it never requests it, and host-rewriting proxies are not supported. An invalid prefix stops the API at startup with `config_rejected` naming the variable (never its value).

**Dropping one PDF.** Drop it on a row or use *Choose or drop PDF*. The upload is checked like any upload: the size cap (413 over it), the `%PDF-` signature (415 otherwise), a safe file name, and a byte-identical file already in the library is reported as such (the paper becomes *in library*; nothing is written and there is nothing to undo). The PDF is then read by the library's bounded probe (title, first pages, DOIs) and matched to the paper. Each file is its own request, so the size cap applies per file and one failure never fails the others.

**Matching rules and verdicts.**

| Verdict | When | What happens |
|---|---|---|
| Strong | the paper's DOI is in the PDF (in its metadata or the top of its first pages, or the titles agree as well), or the paper has no DOI and the titles agree closely (similarity at least 0.9) | filed at once, with a note *Filed <file> against <title> (strong match)* and an **Undo** button |
| Weak | only the titles are similar (0.6 to 0.9), the DOI is only buried in the text (it may just be cited), or the PDF has no readable text (scanned, encrypted) | nothing is stored; a dialog asks, with **File anyway** |
| Mismatch | the PDF names a different DOI than the paper | nothing is stored; the dialog shows both DOIs and both titles side by side with a plain warning (a preprint or repository copy of the same work can carry its own DOI, but it may also be the wrong paper); **File anyway** needs an explicit tick |

When the PDF's DOI belongs to *another* paper still waiting in the same run, the dialog also offers **File it under <title> instead** (the request repeats with `to=<candidate id>`) instead of calling it a mismatch. A weak or mismatching answer stores nothing: no file, no manifest row, no change to the paper.

**Provenance.** A filing made this way is recorded on the candidate and on the category manifest row, next to who supplied it (`supplied_by`: the signed-in user's subject, the operator subject on `:local`):

| `provenance` | Meaning |
|---|---|
| `user_supplied` | a strong match |
| `user_supplied_confirmed` | a weak match the user confirmed |
| `user_supplied_mismatch_confirmed` | a mismatch the user confirmed; the candidate also records `match` with both DOIs and both titles |

The Library **Papers** table shows a small *Supplied by hand* badge (the hover text says how it was matched) for these papers; `GET /v1/library/papers` carries the same `provenance` field, read from the file's own manifest row.

**Undo.** The *Filed ... Undo* note reverses the filing cleanly: the file is deleted (only if its sha256 is still the one filed, never a link), its manifest row and catalog row are removed (other rows are untouched), and the paper returns to the status it had (paywalled, blocked or failed), so the run's counts follow. An identical file that was already in the library and a paper the harvester downloaded itself cannot be undone (409).

**Dropping many PDFs.** The area at the top of the list takes at most **20 PDFs per drop** (more are refused whole with a plain message and nothing is sent). Every file is sent as its own `POST /v1/library/harvest/runs/{run_id}/pdf` request, two at a time, and matched against all open papers of the run. A table lists, per file, the matched paper and the result: a strong match is filed (with Undo), a weak one waits for **Confirm** (the candidate route with `confirm=true`), a file that matches nothing, or ties between papers, is listed as *No match* and never stored, and a file that fails (too large, not a PDF) shows its own error without stopping the others.

**Rights.** Text-mining rights for subscription content are the operator's responsibility to confirm; the tool only files what a person with access supplies. The same line is shown on the Needs a PDF list.

## How free links are found

OpenAlex lists some open-access PDF links directly; the Harvester uses those first. For an **open-access** paper whose listed links give nothing (or that has none), it then looks for more free links, lazily, only on the paper's **open-access locations** (`is_oa` true or the best open-access location; a location OpenAlex does not call open access is never followed), and never through a metered route. The rule that found the link that was used is stored on the candidate (`link_rule`, also in its detail: "found via ..."):

| Rule | What it does |
|---|---|
| `arxiv`, `openalex_selector` | the links the source listed (as before) |
| `oa_pdf_url` | any `pdf_url` of an open-access location, whatever its shape (the shared selector kept only URLs that look like PDFs) |
| `zenodo_record` | a Zenodo record page: the record's own file list (one request to `zenodo.org/api/records/<id>`), the first `.pdf` file |
| `bhl_part`, `bhl_item` | a Biodiversity Heritage Library part or item page: `/partpdf/<id>` or `/itempdf/<id>` |
| `landing_citation_pdf_url` | any other landing page of an open-access location (handles, SciELO, DSpace, OJS, a publisher page of an open-access article): the page's `citation_pdf_url` meta tag; at most 2 pages per paper, each at most 1 MiB |

Every request goes through the same network check as a download (scheme, port and public-address check on every redirect hop), downloads keep the `%PDF-` signature and size caps, and a link that is blocked on a redirect hop names that hop's host. Repositories and journals that serve these PDFs from other hosts need those hosts on the deployment's egress allowlist.

## What the statuses mean

| Status | Meaning |
|---|---|
| Paywalled | genuinely not open access: OpenAlex lists no open-access copy (`is_oa` false, no open-access location). A person completes it: open the paper at the publisher in their own browser, save the PDF, drop it on the row |
| Blocked by network policy | the paper is open access, but this deployment's network policy refused the host (the detail names it, for example `blocked by network policy (private_address) at example.org`, or `proxy_refused` when the egress proxy's allowlist said no). Fix the allowlist or supply the PDF by hand; it is never counted as paywalled |
| Failed | open access, but the fetch failed for another reason (timeout, network error, an HTTP 401/403/5xx from the host, a link that is not a PDF, no direct PDF link); the detail gives the reason and the host |
| Downloaded / Filed / In library / Skipped / Dismissed | as before |

The detail never holds a URL path, query or key, only the host and the reason.

Reasons given for `blocked`: `private_address` (the host resolves to a private or otherwise non-public address in this deployment), `unresolvable` (the host does not resolve from the server), `scheme` and `credentials_in_url` (only plain http(s) links without user-info are fetched), `proxy_refused` (the egress proxy's allowlist said no), `too_many_redirects`, and **`port`**: the link names a port other than 80 or 443 (for example `http://host:8080/file.pdf`), which the network policy never connects to. Every `http://` link is tried over `https://` first (port 443, the explicit port dropped, still through the network check): a deployment whose egress proxy allows CONNECT on 443 only refuses a plain GET on port 80 even though the network check passed it. If the https attempt works the candidate records the rule as `<rule>+https_upgrade` and its detail says the link was upgraded; if not, the link as listed is tried, and the status reports what that gave.

## Not used: content.openalex.org

OpenAlex offers cached full-text PDFs for about 60 million open-access works at `https://content.openalex.org/works/<id>.pdf`. It is **metered**: a key is required (a keyless request answers HTTP 401) and each download costs about $0.01 (OpenAlex's example-costs page lists the cached PDF at $10 per 1,000 calls; a free key's $1/day budget covers about 100). The PDFs keep their original copyright. **This is deliberately not used** (owner decision 2026-11-24): the Harvester does not request `content_urls`, does not use it as a candidate URL and has no pay-per-fetch route. Open-access papers are fetched only from the free links OpenAlex lists (repository and publisher open-access locations). Do not propose it again without a new decision.

## Planned: bioRxiv

bioRxiv is not searched yet. The plan is to search it through OpenAlex with `filter=primary_location.source.id:<bioRxiv source id>`; the source id is to be looked up first with `/sources?search=biorxiv` (not yet done). Nothing is built for this now. bioRxiv's own API has no keyword search, so it cannot be used as a source directly.
