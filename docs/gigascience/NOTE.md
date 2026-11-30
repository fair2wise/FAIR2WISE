# GigaScience reproducibility snapshot (main at 622cb587, 2026-06-19)

Release 1 merged `forge_merge` into `main`. The FORGE migration replaced the root `README.md`, `Dockerfile`,
`docker-compose.yml`, `.env.example`, `.dockerignore`, `.gitignore` and `requirements.txt`, and moved or removed
`app/modules/extract_terms.py` and `app/modules/kg_rag_ollama.py`. The versions that `main` carried for the
GigaScience submission (the Ollama quick start, the `kg-rag` plus Open WebUI compose file, the pinned
`requirements.txt`, the `llama3.2:latest` reviewer default) are kept here unchanged, with a `.main` marker and, for
code and container files, a `.txt` suffix so tools do not pick them up.

The same bytes are reachable in git history: `git show 622cb587:<path>`.
Still on `main` after the merge, untouched: `polymer_papers/corpus_manifest.csv`, `storage/competency_questions/`,
`storage/knowledge_gaps/`. The legacy command paths named in `README.main.md` (`app/modules/extract_terms.py`,
`app/modules/kg_rag_ollama.py`) now live under `app/modules/legacy/`; the snapshot does not rewrite them.
