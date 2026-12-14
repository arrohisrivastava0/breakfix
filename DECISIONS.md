CURRENT STAGE: 0

## Decisions Log

### 2026-12-12 — Packaging & Dev Tooling (Stage 0)
- **What:** Configured `pyproject.toml` with `setuptools` (`setuptools.build_meta`), `src/` layout discovery, `requires-python = ">=3.12"`, empty `dependencies = []`, and `dev` extras `["pytest", "ruff"]`.
- **Why:** `setuptools` is the standard PEP 517/518 backend with native `src/` layout support; `src/` layout prevents accidental imports from the repo root; zero runtime dependencies keeps Stage 0 minimal; `pytest` and `ruff` cover testing and linting.
- **Alternatives rejected:** `hatchling`/`flit_core` (unnecessary extra build tooling) and flat layout (weaker import isolation).

### 2026-12-12 — Stage 0 GitHub Sample Probe & `requests` Dependency
- **What:** Added `requests>=2.31` as the sole runtime dependency and implemented `src/breakfix/ingest/github_sample.py` as a Phase 1 data-shape probe fetching labels, closed issues, comments, and timeline events from `pandas-dev/pandas` (no `/pulls` endpoint).
- **Why:** `requests` simplifies session headers, retries, and clean HTTP testing. This run is strictly a **Phase 1 probe of data shape**, not an unbiased sample, and must never be used as evaluation data (committed index at `data/probe_manifest.json`; raw payloads stay in git-ignored `data/raw/`).
- **Filtering (`since`):** `--since` filters on `updated_at`, not `created_at`. No creation-date filtering or GitHub Search API is used yet.
- **Duplicate detection:** Native duplicate markers (`marked_as_duplicate` / `unmarked_as_duplicate` timeline events and `state_reason="duplicate"`) exist only for recent closures. Future duplicate detection must combine four signals: `state_reason`, timeline events, labels, and closing-comment text.
- **Fixing-PR identification:** `cross-referenced` events are NOT treated as fixing PRs; raw timeline data is stored only, and fixing-PR identification is deferred to a later decision.
- **Caching:** Cache key is SHA-256 of canonical `(endpoint, sorted params)`. Writes are atomic (temp file + rename). Cache entries never expire by default (`--refresh` bypasses). HTTP `404`/`410` responses are handled explicitly and recorded without caching as successful data.
- **Alternatives rejected:** Treating `cross-referenced` as fixing PRs (high false-positive rate), using Search API for `created_at` filtering (deferred), and caching `Authorization` headers or `404`/`410` responses as valid data.

### 2026-12-12 — Stage 0 Probe Revisions (Linked PRs, Error Envelopes, Zero-Comment Skip)
- **What:** Added raw `GET /repos/{owner}/{repo}/pulls/{pull_number}` fetching for deduplicated same-repo PRs discovered in `cross-referenced` timeline events; preserved redacted raw bodies and safe headers for failed responses (including `404`/`410`) under `data/raw/errors/`; skipped `/comments` requests when an issue reports `comments == 0`.
- **Why:** Raw PR payloads are needed to inspect data shape during the Phase 1 probe (fixing-PR classification remains deferred); preserving failed response bodies/headers aids debugging without polluting `data/raw/cache/` or leaking tokens; skipping zero-comment issues reduces unnecessary API calls.

### 2026-12-12 — Strict Primary Rate-Limit Reset Handling
- **What:** Updated `_rate_limit_wait_seconds()` so `X-RateLimit-Remaining: 0` requires a valid `X-RateLimit-Reset` (missing/invalid raises `GitHubAPIError` and saves the error envelope instead of falling back to 60s), and when both `Retry-After` and a valid primary reset apply, sleeps for `max(retry_after, primary_reset_wait)`.
- **Why:** Prevents premature retries during primary hourly quota exhaustion (including `Retry-After: 0` with `remaining=0`). Secondary rate limits without primary exhaustion retain 60s exponential backoff.

### 2026-12-14 — Stage 0 Manual Candidate Review Criteria
- **What:** Recorded hand-checked Stage 0 probe candidate-pair observations in `data/manual_candidate_review.json` (`not_for_eval: true`), strictly separate from `evals/`.
- **Criteria:**
  - `confirmed_duplicate`: An explicit maintainer duplicate designation, with the underlying reported problem consistent between the issues.
  - `related_not_duplicate`: Evidence suggests a relationship, but the reports describe distinct or potentially distinct problems.
  - `not_a_pair`: Invalid candidate, such as a self-reference.
