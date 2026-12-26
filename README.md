# OSINT Forge

OSINT Forge turns public feeds into records you can check: where each one came from, when it was read, and how sure it is.

![A world map of 55 earthquakes with a line from the strongest one, near Tonga, to its source record](docs/images/dashboard.png)

This is one real day from the US Geological Survey, saved on 12 October 2026 and replayed through Forge. To try it, open [`osint_forge/dashboard/index.html`](osint_forge/dashboard/index.html) in a browser. It needs no server and no network.

Behind the page is a Python package that runs research missions with a person in charge: saved mission state in SQLite, human review, personal-data screening, locked schemas and dry runs by default.

<!-- public-floorplan:start -->
## Explore the architecture

[**Open the interactive Floorplan**](https://zacharon.github.io/Zacharon/floorplans/osint-forge.html) · [Standalone HTML file](docs/floorplan.html)

A map of this repository’s public source at `239c9570`. Public-source map; retained file set from the reviewed local map, refreshed against the public revision.
<!-- public-floorplan:end -->

## Current status

- Missions run dry by default. They read synthetic GDELT-like records from `tests/fixtures/gdelt/` and make no network calls.
- GDELT and USGS are the only sources that can go live, and only with explicit operator flags.
- Reddit, Telegram and X are registered but disabled.
- GDELT article results often have no coordinates, so a wider live map waits until place lookup is checked. Other sources wait for an official client, quota rules and a retention policy.

## Structure

| Folder in `osint_forge/` | What it holds |
| --- | --- |
| `orchestrator/` | Mission lifecycle, SQLite mission store, governed tool calls, workspace limits |
| `governance/` | Personal-data screening, locked schemas, budgets, report preconditions |
| `review/` | Human review gate and its command line |
| `ingestion/` | GDELT and USGS readers, source registry and its checker, live pipeline, source discovery |
| `ontology/`, `api/` | Typed record store with history, and the read-only HTTP API over it |
| `analytics/` | Evidence links, source ancestry, source indicators |
| `memory/`, `market/`, `agents/` | Proposal-gated memory graph, internal credit rules, static role definitions |
| `dashboard/` | The offline page shown above, and the sanitized event feed |

`runner/` is a separate artifact runner, described in [docs/runner.md](docs/runner.md). [docs/LOCAL_ARCHITECTURE_MAP.md](docs/LOCAL_ARCHITECTURE_MAP.md) maps the files in more detail.

## Governance Guarantees

- `MissionSupervisor` is the single orchestrator for mission lifecycle, checkpointing, resume, review, and report generation.
- `ToolRegistry.run_governed_tool()` is the required wrapper for tool execution.
- Tool arguments and outputs are scanned by `PIISanitizer` after URL decoding, HTML unescaping, and Unicode NFKC normalization.
- Tool outputs must validate against a locked `CaseFileManifest` schema.
- SQLite is authoritative for mission state, review requests, artifact hashes, governance events, tool outputs, and ingested records.
- SQLite `tool_executions` records durable `pending/running/completed/failed/blocked` state for governed tool calls.
- Human review approvals are bound to `mission_id + artifact_path + artifact_hash`.
- Report generation fails closed unless required SAT artifacts exist, pass content checks, match current file hashes, and required reviews are approved for the current artifact hashes.
- Resume reconciles SQLite artifact rows, checkpoint hashes, manifest hashes, action-log entries, and files on disk before allowing progress.
- Canonical distributed memory is proposal-gated: agents submit `MemoryProposal` objects and verifier promotion is required before nodes or edges enter canonical state.
- Live adapter outputs normalize into `NormalizedOSINTEvent` records with provenance; raw payloads are stored separately from normalized events.
- Source discovery is a pre-ingestion layer: directory hubs such as Start.me OSINT4ALL and OSINT Framework generate disabled registry proposals, not live events.
- The Agent Capital Market uses internal control credits only. It does not integrate payments or crypto.
- Live map ingestion uses `raw_payloads` for raw source audit records and `normalized_events` for sanitized dashboard events.
- `SourceBiasEstimator` outputs provenance-backed indicators, not truth verdicts or private-person dossiers.
- v3.3 live runs write `live_source_audit` artifacts with source policy version, requested/returned counts, sanitizer/schema results, and hashes written.

## Ontology Core

`osint_forge.ontology` holds typed objects (events, places, organizations, vessels, facilities, documents, claims, assessments) and typed, time-bounded links that must cite evidence. It stores full revision history and an audit log in SQLite or PostgreSQL. This is the record store Live Map will read from. See `docs/ONTOLOGY.md`.

## Forge API

`osint-forge-api --db forge.db` serves the store read-only over HTTP: `/objects`, `/events`, `/claims`, `/assessments`, `/search`, object history, links and neighborhoods, and `/api/events`, a public feed in the shape Live Map already reads. A shared conformance fixture keeps the feed and Live Map's contract in step. See `docs/API.md`.

## Check the source registry

```bash
python -m osint_forge.ingestion.check_registry                  # config/source_registry.json
python -m osint_forge.ingestion.check_registry candidate.json   # a proposed registry
```

It prints JSON and exits 0 (`valid`) or 1 (`review_required`, with the first error). It checks the shape of the file only and opens no source URL. The rules are in the [source policy](docs/LEGAL_SOURCE_POLICY.md#checking-the-registry).

## USGS Earthquakes

USGS is the first source moved from Live Map into Forge. `osint-forge-usgs` writes the USGS summary feed into the ontology as `event` objects, which then appear in `/api/events`:

```bash
osint-forge-usgs --db forge.db --file saved_feed.geojson      # a saved feed
osint-forge-usgs --db forge.db --live --confirm-live          # the live feed, gated by config/source_registry.json
```

An unchanged feature writes nothing, and a USGS correction becomes a new revision. Out-of-order corrections are ignored. A deleted feature leaves the public feed but keeps its history. Source links are kept only on `earthquake.usgs.gov`. The code is in `osint_forge/ingestion/usgs.py`, and the tests use the hand-built fixture `tests/fixtures/usgs/summary_feed.json`.

Records need a valid source `updated` timestamp for correction ordering; retrieval time never substitutes for it. A newer withdrawal advances that timestamp even when the event is already withdrawn. Missing records in a rolling summary feed are not treated as withdrawals. Explicit deletion of an unknown id currently writes nothing; withdrawal history is retained for previously ingested events.

## Investigative Assistant (fixture-only)

`osint_forge.investigation` answers funds-path, outflow and mention-resolution questions over a fictional case file. Every link must cite verbatim, hash-checked source text. Name-alike organizations are never merged. Copies count once as corroboration. Positive findings need human review. Jobs are durable SQLite jobs with idempotent retry, cancel and crash recovery, and traces are redacted. No model or network calls; no real people or accounts.

```powershell
python -m osint_forge.investigation --db .\workspace\investigation.db ask --case-file .\tests\fixtures\investigation\case_harbor_grants.json --question-id Q1 --key q1
```

Runbook, capability contract, benchmarks and limits: [docs/INVESTIGATIVE_ASSISTANT.md](docs/INVESTIGATIVE_ASSISTANT.md). Acceptance: `python -m pytest -q tests/test_investigative_assistant.py`.

## Agentic Intelligence Layers

- `osint_forge.ingestion.live_adapters` defines `IngestionAdapter`, `NormalizedOSINTEvent`, health tracking, raw-payload storage, deduplication, rate limiting, retries, and source-specific adapters for GDELT, Reddit, Telegram, and X.
- `osint_forge.ingestion.live_pipeline` gates GDELT live ingestion behind source registry policy, explicit operator flags, checklist approval, PII scanning, and separate raw/normalized persistence.
- `osint_forge.ingestion.registry_inference` defines the Source Discovery Engine for OSINT directory hubs, taxonomy classification, legal-risk estimation, disabled registry proposals, and source graph diffs.
- `osint_forge.memory.graph` defines provenance-preserving `MemoryNode`, `MemoryEdge`, `MemoryProposal`, append-only graph events, verifier promotion/rejection, contradiction edges, graph traversal, and local vector-style retrieval.
- `osint_forge.market.capital_market` defines `AgentAccount`, `MemoryBid`, `MarketDecision`, `CreditLedger`, `MemoryAuctioneer`, `ReputationEngine`, `BudgetGovernor`, and `AntiGoodhartGuard`.
- `osint_forge.analytics.source_bias` defines public source/creator indicator scoring with provenance and privacy guardrails.
- `osint_forge.agents.roles` defines static agent role specifications without autonomous spawning.

## Run a dry-run mission

```powershell
python -m osint_forge.main --db .\osint_forge.db dry-run --mission m-001 --query "Analyze public event trends in dry run mode"
```

Files go to `workspace/m-001`. Add `--gdelt-fixture-dir <folder>` to read your own local JSON or CSV records. Running the same mission again reuses finished steps and adds no duplicate records.

List what needs review, then approve both files:

```powershell
python -m osint_forge.review.review_cli --db .\osint_forge.db --mission m-001 list
python -m osint_forge.review.review_cli --db .\osint_forge.db --mission m-001 approve output/sat/ach-evidence-matrix.md --reviewer "analyst" --reason "Dry-run SAT artifact reviewed"
python -m osint_forge.review.review_cli --db .\osint_forge.db --mission m-001 approve output/sat/devil-advocate-counterarguments.md --reviewer "analyst" --reason "Dry-run SAT artifact reviewed"
```

Write the report:

```powershell
python -m osint_forge.main --db .\osint_forge.db report --mission m-001
```

Mission commands print JSON. When Forge refuses a run, for example because a file is not approved or was changed after review, the JSON gives a `status` and a `reason` and the command exits 1.

## Live GDELT collection

Complete [PRE_INGESTION_CHECKLIST.md](PRE_INGESTION_CHECKLIST.md) first. All three flags are required, and the mission id must not belong to a dry run:

```powershell
python -m osint_forge.main --db .\osint_forge.db live-map --mission m-live-001 --query "port delays" --source gdelt --live --confirm-live --checklist-approved --max-records 25
```

Add `--capture-sanitized-fixture <file>` to save a sanitized copy of the response for tests. Read the sanitized events with:

```powershell
python -m osint_forge.main --db .\osint_forge.db events --mission m-live-001
```

Leave out `--mission` to read events from every mission.

## Source discovery

`discover-sources` turns a saved directory page (Start.me, OSINT Framework or a GitHub list) into source proposals. Every proposal starts disabled until someone reviews it and connects a real reader:

```powershell
python -m osint_forge.main discover-sources --hub-id osint4all --hub-kind startme --hub-url https://start.me/p/L1rEYQ/osint4all --html-file .\workspace\source-discovery\osint4all.html
```

See [docs/SOURCE_DISCOVERY_LAYER.md](docs/SOURCE_DISCOVERY_LAYER.md).

## Tests

```bash
python -m unittest discover -s tests
node tests/test_dashboard_presentation.cjs
python -m osint_forge.ingestion.check_registry
```

PostgreSQL contract tests run when `FORGE_TEST_DATABASE_URL` points at a disposable database (`pip install 'osint-forge[postgres]'`). Without it they are skipped.

## License

Licensed under the [Apache License 2.0](LICENSE).

Read-only kernel ledger inspection: see [shared contract adapter](docs/SHARED_CONTRACT_ADAPTER.md)
for the shared human/agent command, synthetic fixture and validation boundaries.
