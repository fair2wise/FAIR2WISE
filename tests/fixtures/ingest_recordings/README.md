# Recorded real-model ingest runs (0.1.7, D2)

Each folder here is one recorded run that `tests/packaging/test_ingest_replay.py` replays offline:

- `recording.jsonl`: the model replies, as `scripts/ingest_real_run.py --record` writes them;
- `paper.pdf`: the paper that was ingested (open access, licence allowing redistribution);
- `meta.json`: `{"doi": ..., "model": ..., "merge_during_extraction": false, "max_model_calls": 300,
  "calls": <calls of the real run>, "estimate_calls": <the plan's estimate>}`;
- optionally `labels.json`: the hand-labelled terms and relations (`f2w.term_extractor.quality`).

The replay checks that the run makes the same calls offline, that the estimate is within ±50% of the real count, and
that a limit stops it with no further call.
