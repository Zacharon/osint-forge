# OSINT Forge — Repository Working Agreements

Governed async OSINT mission orchestration package (Python 3.11+, SQLite mission/governance store, privacy-hardened tool execution).

## Architectural Invariants

- `MissionSupervisor` is the single orchestrator for mission lifecycle, checkpointing, resume, review, and report generation.
- Every tool a mission calls must go through `ToolRegistry.run_governed_tool()` with `PIISanitizer` scanning (after URL/HTML/NFKC normalization) and locked `CaseFileManifest` schema validation. Live collection is the one documented exception: it runs outside the supervisor, behind the source registry and operator flags (`docs/MISSION_LIFECYCLE_V32.md`).
- SQLite is authoritative for mission state, review requests, artifact hashes, governance events, tool outputs, and ingested records.
- Human review approvals bind to `mission_id + artifact_path + artifact_hash`; report generation must fail closed if hashes or SAT preconditions drift.
- Canonical memory updates remain proposal-gated (`MemoryProposal` + verifier promotion).
- Default mode is dry-run/fixture-only. Never enable live ingestion (`--live --confirm-live`, and for `live-map` also `--checklist-approved`) or activate disabled scaffolds (Reddit, Telegram, X) without explicit owner authorization.
- Never commit secrets, `.env*`, real PII captures, or automatic AI co-author trailers.

## Required Verification

```powershell
python -m unittest discover -s tests -v
ruff check .
python -m osint_forge.ingestion.check_registry
node tests/test_dashboard_presentation.cjs
```

- These are the commands CI runs; `tests/test_agent_instructions.py` fails if they drift apart. Lint rules live in `pyproject.toml`. If `ruff` is not on PATH, use `python -m ruff check .`.

- Check `40_Knowledge/Obsidian_Vault/01_PROJECTS/OSINT_Forge/PROJECT_STATE.md` for current milestone gates before release or push work.
