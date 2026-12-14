# OSINT Forge — Repository Working Agreements

Governed async OSINT mission orchestration package (Python 3.11+, SQLite mission/governance store, privacy-hardened tool execution).

## Architectural Invariants

- `MissionSupervisor` is the single orchestrator for mission lifecycle, checkpointing, resume, review, and report generation.
- All tool execution must go through `ToolRegistry.run_governed_tool()` with `PIISanitizer` scanning (after URL/HTML/NFKC normalization) and locked `CaseFileManifest` schema validation.
- SQLite is authoritative for mission state, review requests, artifact hashes, governance events, tool outputs, and ingested records.
- Human review approvals bind to `mission_id + artifact_path + artifact_hash`; report generation must fail closed if hashes or SAT preconditions drift.
- Canonical memory updates remain proposal-gated (`MemoryProposal` + verifier promotion).
- Default mode is dry-run/fixture-only. Never enable live ingestion (`--live --confirm-live --checklist-approved`) or activate disabled scaffolds (Reddit, Telegram, X) without explicit owner authorization.
- Never commit secrets, `.env*`, real PII captures, or automatic AI co-author trailers.

## Required Verification

```powershell
python -m unittest discover -s tests -v
ruff check --select E,F,B,S osint_forge tests
```

- Check `40_Knowledge/Obsidian_Vault/01_PROJECTS/OSINT_Forge/PROJECT_STATE.md` for current milestone gates before release or push work.
