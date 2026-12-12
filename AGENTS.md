# AGENTS.md — BreakFix

BreakFix is a version-aware debugging assistant for pandas upgrade failures
(2.x -> 3.0). It retrieves evidence from issues, PRs and release notes, verifies
suggested API symbols without an LLM, and abstains when evidence is weak.

Work only on the stage marked CURRENT in `DECISIONS.md`.
Stages: 0 Feasibility, 1a Retrieval, 1b Generation+API, 2 Verifier, 3 Agent, 4 ML.

## 1. How to work
- Plan first. Summarize your understanding, list the files you will touch, and
  wait for my approval before editing.
- Keep changes small: one concern per change, minimal diffs.
- Before a change is accepted, report: (a) what was implemented, (b) affected
  files, (c) design decisions and alternatives rejected, (d) tests run and results.
- Python 3.12 (Ubuntu on WSL), always inside the project's `.venv`. Type hints
  on all public functions, `pytest`, `ruff`. Never `pip install` outside the venv.
- Do not add dependencies without asking and stating why.
- Verify that any library, function or signature exists (inspect it or run it)
  before using it. Do not rely on memory.
- Log every decision in `DECISIONS.md`: what, why, alternatives rejected.
- Every new module gets a test that fails when its logic is broken.

## 2. Evaluation integrity (hard rules)
- NEVER modify evaluation labels, expected outputs, thresholds, or test
  assertions to make an implementation pass. If a test or gate looks wrong, stop
  and tell me. I decide.
- Do not edit `evals/datasets/` or `evals/gates.yaml` without my explicit approval.
- Splits are time-based (train/dev/test) and frozen in the dataset manifest.
  Retrieval tuning, prompt optimization, threshold calibration and model
  selection use the DEV split only. Never use test data for any of these.
- The test split is run only when I explicitly instruct it, at stage milestones.
  Append every test run to `evals/test_runs.log`.
- Evaluation context exclusion, for each query: exclude the query issue itself,
  its duplicate cluster, linked fixing PRs/commits, and any document or comment
  created or edited after the query's timestamp. For abstention tests, also
  remove the gold document and everything equivalent to it.
- Compare against the baselines listed in `evals/gates.yaml`. Success gates are
  fixed before experiments are run.

## 3. Temporal and version rules
- Preserve `created_at`, `updated_at` and `closed_at` on every document through
  ingestion. Never drop or overwrite them.
- Enforce temporal filtering in the retrieval layer, not only in the eval
  harness, and cover it with tests (including a test that a post-query
  document is never returned).
- Version filters (from/to pandas version) are likewise enforced in retrieval
  and tested.
- Documents with unreliable timestamps are excluded from eval context and flagged.

## 4. Reproducibility
- Record for every run: LLM name and version, embedding model and version,
  reranker version, dataset version (manifest hash), random seeds, retrieval
  configuration (k, RRF constant, filters, thresholds) and git commit.
- Every evaluation run writes `results/<run_id>.json` containing its full
  configuration and metrics. A metric without a result file is not reportable.
- Fix and record random seeds.
- Cache LLM responses on disk keyed by hash(model, prompt, params). No live LLM
  calls in tests or CI. Cache raw GitHub API responses on disk too.

## 5. Answers and verification honesty
- Generated answers must separate **Verified** statements (supported by cited
  evidence) from **Inferred** statements (explanation not directly supported).
  Every verified claim carries a citation ID that exists in the retrieved context.
- API-existence verification shows only that a symbol exists in the target
  pandas version. NEVER state or imply it proves a fix is semantically correct.
  Use wording like "symbols verified to exist in pandas X", not "fix verified".
- No-exception (silent behavior change) reports: search release notes, mark the
  answer `behavior_unverified`, and log it.
- Failing frames owned by another package: flag `scope_suspect` and abstain.
- Abstain when evidence is weak. Report abstention precision and recall.

## 6. Architecture rules
- Prefer deterministic code (regex, metadata filters, thresholds) over LLM
  calls. Justify every LLM call in `DECISIONS.md`.
- Do not introduce an orchestration framework (LangGraph or similar) unless its
  benefit is demonstrated against a plain-Python implementation of the same
  flow. Build and evaluate the plain version first.
- Do not add a retrieval or agent stage without an ablation showing it helps.

## 7. Data and secrets
- No secrets in the repo. `.env` is git-ignored.
- Respect GitHub API rate limits; use authenticated requests and cached responses.
- Do not commit raw issue text to a public repo. Publish IDs, scripts and the
  manifest so the dataset can be rebuilt.
