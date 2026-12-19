# OSINT Forge local architecture map

This supplement is based on `8e9a09bb6099a1f487903d32d13c8ded91a5573e`. The base tracks 122 paths, including 46 under `osint_forge`, 9 under `runner`, 8 under `schemas`, 2 under `experiments`, and 33 under `tests`. The [Floorplan](floorplan.html) covers its recorded revision, `239c9570`. Handler execution and code tracing for the offline dashboard are documented in the [work log](LOCAL_ARCHITECTURE_PROGRESS.md).

## Requirements and ownership

- Preserve a governed, auditable mission lifecycle. The supervisor owns mission progress and the mission store owns durable mission state. A review decision is bound to the artifact under review. [Mission lifecycle](MISSION_LIFECYCLE_V32.md)
- Keep the static dashboard useful without an account, a database, or a network connection. Its sample data and current filter values are local to the page. Browser rendering, the mission dashboard projection, and the Forge HTTP API are separate entry points. [Dashboard README](../osint_forge/dashboard/README.md) · [Forge API](API.md)
- Keep raw diagnostic details out of the offline error banner. A fixture browser interaction cannot authorize review, change durable state, or turn the page into a live surface.
- Preserve the runner's artifact contract and the read-only adapter's semantics. A raw or normalized lifecycle label describes ledger evidence. Approval authority is a separate boundary. [Domain language](../CONTEXT.md) · [Shared contract adapter](SHARED_CONTRACT_ADAPTER.md)
- Project state records the adapter merge at this base and leaves owner acceptance and live ingestion unapproved. Vector memory remains a non-production experiment. This assignment covers privacy and offline presentation with synthetic records.

## Source-traced boundaries

| File | Role and dependency direction | Contract and state |
| --- | --- | --- |
| `dashboard/index.html` | Loads `styles.css` and one classic `app.js` script by relative path. Declares controls, panels, and the error banner. | Static page, stable element IDs, and script hooks. Direct local open is the documented entry point. |
| `dashboard/styles.css` | Reads classes and markup from the HTML and JavaScript. | Layout and appearance, including `.hidden`. It owns no record or review state. |
| `dashboard/app.js` | Owns embedded fixture records. Load and input callbacks call `render()`, which filters once and sends the result to the map and timeline. Event, claim, and agent callbacks write to the shared inspector. | Samples live in memory. Search and filter state live in form elements. The browser has neither persistence nor an API client here. Empty results now clear the automatic inspector selection. |
| `governance/pii_sanitizer.py` | `PIISanitizer` owns canonicalization, screening, and the `SanitizerResult` contract. Its optional spaCy path falls back to the built-in path when setup fails. | A safety result is an in-process decision and may carry canonical input or detected values. Its digest field is distinct from those details. It neither powers this fixture page nor supplies a browser redaction API. |
| `runner/shared_contract.py` | Human CLI and `project_ledger` share the implementation. The adapter imports `runner.ledger` and accepts an explicitly supplied trusted contract. | Validates the saved chain and matching artifact bytes before returning detached projections. Invalid input produces exit 2 and no partial JSON. The original record JSON is preserved intentionally. |
| `runner/ledger.py` | Owns the saved artifact ledger format and integrity reader used by the adapter. | Local append-only hash chain under `.kernel_runs/ledger/`. Its logs serve a different purpose from browser feedback. |
| `tests/test_dashboard_scaffold.py`, `tests/test_dashboard_presentation.cjs` | The Python scaffold tests read markup and source. The Node test loads the actual script referenced by the HTML and dispatches the page's handlers through a small DOM double. | Static checks verify existing view names and hooks. Handler checks cover the two changed behaviors. Browser layout, native event dispatch, and actual keyboard behavior need browser evidence. |
| `tests/test_shared_contract.py`, `tests/fixtures/shared_contract/` | The adapter test imports the real reader and projection and supplies a toy contract and synthetic files. | Six ledger records and four referenced artifacts, with checkout byte preservation. An external contract uses a separate opt-in suite. |

The offline dashboard path has one dependency direction from page to script to DOM. JavaScript event callbacks are a UI control flow loop. There is no dependency from the fixture script to either Python projection and no Python import edge from the ledger reader back to the shared-contract adapter. A repository-wide import-cycle analysis was outside this pass.

## Other tracked first-party modules

This inventory uses tracked paths and existing project descriptions. Implementation internals and runtime behavior involving operational surfaces were outside the assignment.

| Modules | Documented boundary |
| --- | --- |
| `osint_forge/main.py` | Mission CLI and composition root. `pyproject.toml` defines its console entry point alongside the review, API, and USGS entry points. |
| `orchestrator/mission_supervisor.py`, `mission_store.py`, `tool_registry.py`, `workspace_jail.py` | Mission lifecycle and resume, SQLite authority, governed tool facade, and local artifact path boundary, respectively. |
| `governance/cost_budgeting.py`, `sat_preconditions.py`, `schema_validator.py` | Budget constraints, report prerequisites, and manifest validation. `pii_sanitizer.py` is mapped above. |
| `review/human_review.py`, `review_cli.py` | Artifact-bound review gate and human command adapter. Stored reviewer labels do not establish application identity, grants, or expiry. |
| `ontology/model.py`, `store.py`, `sql/sqlite.sql`, `sql/postgres/001_ontology.sql` | Typed records and links, revision and audit store, and two backend schemas. The backend contract is documented in [Ontology](ONTOLOGY.md). |
| `api/app.py`, `api/projection.py`, `dashboard/events_api.py` | Forge HTTP entry point, Forge feed presentation, and mission-event presentation. The two projections have different named callers and state owners. No interchangeability proof was attempted. |
| `provenance.py`, `analytics/evidence_linker.py`, `source_ancestry.py`, `source_bias.py` | Shared provenance and analytics contracts. The README identifies their respective evidence, ancestry, and indicator roles. |
| `memory/graph.py`, `market/capital_market.py`, `agents/roles.py` | Proposal-gated graph, internal credit rules, and static role definitions. |
| `ingestion/gdelt_connector.py`, `live_adapters.py`, `live_pipeline.py`, `registry_inference.py`, `source_registry.py`, `usgs.py`, `config/source_registry.json` | Operational collection and discovery inventory. Source policies, connectors, and registry behavior remain outside this assignment. |
| `runner/__main__.py`, `cli.py`, `harness.py`, `provider.py`, `approval.py`, `schema_tools.py` | Runner launch, commands, artifact lifecycle, provider boundary, terminal review decisions, and schema helpers. [Runner](runner.md) describes artifact paths and status transitions. |
| `schemas/{run_state,memory_checkpoint,eval_result,execution_plan,review_decision}.schema.json` | Runner artifact contracts. |
| `schemas/{source_record,evidence_link,uncertainty_assessment}.schema.json` | Evidence and uncertainty contracts for the review packet. [Evidence contracts](evidence-contracts.md) |
| `experiments/vector_memory/retriever.py` | Optional local retrieval experiment. Its package entry and test are tracked separately from production runtime code. |
| `__init__.py` files | Package boundaries and exports. The inventory includes entry files in `osint_forge`, its subpackages, `runner`, and the experiment. |
| `.github/workflows/ci.yml`, `pyproject.toml`, `.gitignore`, `runs/.gitkeep`, `memory_checkpoints/.gitkeep` | Python 3.11/3.12 unittest CI, separate PostgreSQL CI, packaging and optional PostgreSQL driver, and ignored runtime outputs. The Node check is an explicit local command. |

The other tracked tests are grouped below by names and documented owners. Their implementation and results were outside this pass.

| Coverage area | Test names and fixture directories |
| --- | --- |
| Runner and artifact schemas | `test_runner_approval.py`, `test_runner_harness.py`, `test_evidence_contracts.py`, `fixtures/runner/` |
| Local governance and resume | `test_governance.py`, `test_ingestion_resume_idempotency.py`, `test_v32_red_team_harness.py` |
| Ontology and API | `test_ontology.py`, `test_api.py`, `fixtures/contracts/` |
| Operational data sources | `test_gdelt_dry_run_connector.py`, `test_live_ingestion_adapters.py`, `test_live_map_v32.py`, `test_registry_inference.py`, `test_usgs_ingestion.py`, `fixtures/gdelt/`, `fixtures/live/`, `fixtures/usgs/` |
| Memory, credits, and experiment | `test_memory_graph.py`, `test_agent_capital_market.py`, `test_vector_memory_spike.py` |

Captured responses were outside the synthetic-input fence. Network, production cache, session authority, and operational retries remain unverified. SQLite is the default documented local store and PostgreSQL is optional for the ontology. The fixture page has only in-memory state.

## Duplication and alternatives

| Observation | Callers and disposition |
| --- | --- |
| The empty-state pill, map, and timeline already use `filteredEvents()` through `render()`. The inspector independently used the unfiltered first fixture as a fallback. | Delete that fallback. The same result array now determines whether automatic selection exists. Explicit evidence, claim, and agent interactions have their own callbacks. |
| The HTML declared an error banner, and the window error listener replaced its text with `event.message`. | Delete the dynamic assignment. HTML owns public copy, and the handler only makes it visible. There is no second message formatter to keep consistent. |
| `selectEvent`, `selectClaim`, and `selectAgent` each supply different fields to a shared `field()` helper. | Keep the explicit field lists. A generic selection schema adds indirection for three different display contracts. |
| The repo contains the static dashboard, the mission dashboard response, and the ontology feed. | Keep these entry points separate. The CLI calls the mission dashboard response, the HTTP router owns the feed contract, and the static page consumes its own fixtures. Deletion or consolidation would need compatibility evidence and a new scope. |
| The adapter uses the ledger reader's private path helper. | Preserve the already-reviewed trusted-root boundary. A public path-confinement abstraction or filesystem concurrency change would require its own acceptance and audit. |
| Vanilla DOM and Node's standard library cover the current presentation and test needs. | Keep the local page and dependency-free handler test. A UI framework, shared ingestion model, browser dependency, or DB migration provides no benefit for the two fixed interactions. |
