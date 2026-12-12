CURRENT STAGE: 0

## Decisions Log

### 2026-12-12 — Packaging & Dev Tooling (Stage 0)
- **What:** Configured `pyproject.toml` with `setuptools` (`setuptools.build_meta`), `src/` layout discovery, `requires-python = ">=3.12"`, empty `dependencies = []`, and `dev` extras `["pytest", "ruff"]`.
- **Why:** `setuptools` is the standard PEP 517/518 backend with native `src/` layout support; `src/` layout prevents accidental imports from the repo root; zero runtime dependencies keeps Stage 0 minimal; `pytest` and `ruff` cover testing and linting.
- **Alternatives rejected:** `hatchling`/`flit_core` (unnecessary extra build tooling) and flat layout (weaker import isolation).
