# Investigative assistant (fixture-only)

`osint_forge.investigation` upgrades the existing source-linked analysis
(`analytics/source_ancestry.py`, the evidence-contract schemas and the PII gate)
into an analyst-facing assistant that answers a small set of questions over a
**fictional** funds-flow case. Each answer is a draft finding with verifiable
citations, uncertainty, conflicts, dead ends and tool limits. Positive findings
stay drafts until a person approves them.

It is a training and engineering slice. It reads local case files only, calls no
model or network, and has no connector for real records. Educational use only:
no surveillance of real targets, no deanonymization, no analysis of real private
transactions.

## What it does

| Piece | Module | Behavior |
|---|---|---|
| Provenance graph | `graph.py` | An assertion enters the graph only if it cites a known, unblocked source, its quote appears verbatim in that source, **and** every structured fact it carries is stated in that quote: sender before receiver, the amount as a whole number token, the date, the party names and registry ids. Rejected assertions keep a reason (`citation_not_found`, `structured_fields_not_in_quote`, `source_blocked`, `unknown_source`, `pii_gate` and others) and never create a link. |
| PII gate | `graph.sanitize_case` | Every source, organization and mention runs through the existing `PIISanitizer`. Blocked or pre-marked sources are rebuilt from an allowlist (id, reason, text hash). Citations into them keep only a quote hash. Only `case_id`, `title`, `sources`, `entities` and `assertions` are persisted; questions, notes and reference answers are not. |
| Typed retrieval | `CaseGraph.retrieve` | Kinds: `organization`, `account`, `transfer`, `source`, `assertion`. Exact filters use per-field indexes; text uses TF-IDF. Unknown kinds are refused. |
| Matching with uncertainty | `matching.py` | Bands: `same` (shared registry id), `possible` (name only, never auto-merged), `conflict` (same registry id, very different name), `distinct` (different registry ids, whatever the names). Path search crosses only `same`. Question endpoints resolve **only** by registry id; a name returns candidates (`endpoint_needs_registry_id`) and never starts a search. |
| Question pipeline | `assistant.py` | `resolve → search → assess → compose`, deterministic and JSON-checkpointed. Questions: `funds_path`, `outflows`, `resolve_mention`. |
| Corroboration | `assess` | Supporting sources (with any `primary_source_id`) are clustered with `analyze_source_ancestry`. A syndicated copy counts as **one** source. The exported count is the weakest supported claim's count; context citations never count. |
| Durable jobs | `service.py` | SQLite (WAL) jobs with idempotency keys bound to case + question, per-step checkpoints, bounded retry with backoff, lease-token fencing, cancel checks before every attempt and before completion, lease-based crash recovery, receipts on every transition and redacted traces. |
| Human review | `service.review` | Human-only. Bound to the exact `finding_hash`. A stale hash or a second decision gets a conflict. |
| Independent checks | `verify.py`, `service.replay` | `verify.py` uses only the standard library and checks by finding kind: every directed hop or outflow needs its own supporting quote naming sender before receiver, and endpoint citations must be verbatim and state the organization's name and registry id. `replay` rebuilds the graph from durable state, in a fresh process if you like, and compares finding hashes. |
| Agent capability | `agent_tools.py` | Seven documented tools over the same service commands. Review and ingest are not offered to agents. |

### Finding statuses

| Status | Means | Review |
|---|---|---|
| `supported` | A ledger path exists and every hop and holder has a verified citation. | required |
| `supported_with_conflicts` | Same, but sources disagree (amount or date). Conflicts are listed per edge. | required |
| `unverified_claim` | No ledger path after an exhaustive search. A claim exists, but its names do not resolve to one registry entity. | required |
| `possible_match` | A mention resembles one or more organizations by name only. | required |
| `limit_reached` | The search hit a depth or expansion limit. Inconclusive, **not** "no". | no |
| `no_evidence` | Unknown endpoint, name-only endpoint (`endpoint_needs_registry_id`, with candidates), the same organization on both ends, no attributed ledger, or no recorded path or outflow. Absence of evidence is not evidence of absence. | no |

## Runbook

Everything is the CLI `python -m osint_forge.investigation` (JSON on stdout). It
can also be installed as `osint-forge-investigate`.

```powershell
$db = ".\workspace\investigation.db"
$case = ".\tests\fixtures\investigation\case_harbor_grants.json"

python -m osint_forge.investigation --db $db --actor-id analyst-1 ingest --case-file $case
python -m osint_forge.investigation --db $db --actor-id analyst-1 ask --case-file $case --question-id Q1 --key q1-first
python -m osint_forge.investigation --db $db status --job <job_id>
python -m osint_forge.investigation --db $db trace --job <job_id>
python -m osint_forge.investigation --db $db verify --job <job_id> --case-file $case
python -m osint_forge.investigation --db $db replay --job <job_id>
python -m osint_forge.investigation --db $db --actor-id analyst-1 review --job <job_id> --decision approve --reason "citations checked" --finding-hash <finding_hash>
python -m osint_forge.investigation --db $db export --job <job_id>        # evidence-contract bundle
python -m osint_forge.investigation --db $db retrieve --case-id CASE-HARBOR-001 --kind transfer --filter from_account=ACCT-B1
```

Exit codes: `0` ok · `1` other failure, such as a database that cannot be opened ·
`2` invalid request · `3` denied · `4` conflict (stale
hash, idempotency mismatch, finished job) · `5` not found · `6` verification failed.

| Situation | Action |
|---|---|
| A command times out or the reply is lost | Run the same `ask` with the **same key**. You get the original job back (`replayed: true`) and nothing runs twice. |
| Key reused for a different question | Exit 4 `idempotency_conflict`. Pick a new key. |
| Job `failed` (retries exhausted) | Fix the cause, then `retry --job`. Completed steps are not repeated. |
| Process killed mid-run (job stuck `running`) | `recover`. It resumes jobs whose heartbeat is older than the lease (30 s default), starting from the last completed step. `run` or `recover` on a job whose heartbeat is still fresh refuses (exit 4), so two workers never run one job. |
| Need to stop a job | `cancel --job`. Queued jobs stop at once. Running jobs stop before their next attempt, including a retry after backoff, or before completion. Output from a step already running is discarded. Finished jobs refuse (exit 4). Humans may cancel any job; agents only their own. |
| A slow worker resumes after another took over | Its next checkpoint, including the retry log before a backoff, sees a different lease token and stops with a conflict. It cannot overwrite the newer outcome or a review. |
| Two operators retry the same failed job | The status is re-read inside the retry transaction. The second retry gets a conflict (exit 4) and cannot reopen a decided job. |
| Same-key `ask` while another worker holds the job | Returns the job's current state instead of an error. `replayed` describes only the submission: it is `true` when the key was seen before. |
| A retry is accepted but another worker claims the job first | `retry` returns the job's current state instead of an error. |
| `recover` lists fewer jobs than the scan found | Each candidate is re-checked under the claim lock. A job finished, requeued or re-leased since the scan is skipped, not reported as recovered. |
| `replay` says `engine_version_mismatch` | The finding came from an older rule set. It is still the recorded finding. Ask again under a new key to get a current-engine finding to compare. |
| Review refused with conflict | The finding changed or was already decided. Re-read `status` and review the current `finding_hash`. |
| `verify` exits 6 | A citation no longer matches the case file, or a status rule broke. Do not approve. Inspect `problems`. |
| `replay` shows `match: false` | The stored finding no longer follows from stored evidence (code or data drift). Treat the finding as stale. |

Operator smoke test (22 steps through real CLI subprocesses on a throwaway DB):
`python docs/evidence/investigative-assistant/operator_smoke.py`.

## Capability contract

| Capability (v1) | Human control | Agent tool | R/W | Notes |
|---|---|---|---|---|
| ingest case | `ingest` | none | W | human only; same content → `unchanged`; changed content under the same `case_id` → conflict |
| ask / submit | `ask`, `submit` | `investigation.ask` | W | idempotency scope is the principal (`kind:actor_id`), and the payload identity is case + question; lookup and insert share one transaction; keys do not expire in this slice. The CLI gates the question before any implicit ingest. |
| run / retry / recover | `run`, `retry`, `recover` | none | W | at most 3 attempts per step, backoff 0.05·2ⁿ s |
| cancel | `cancel` | `investigation.cancel` | W | agents only on their own jobs |
| status / trace / receipts | `status`, `trace`, `receipts` | `investigation.status`, `investigation.trace` | R | receipts keep an allowlist of summary fields (ids, hashes, counts, fixed codes); refused input is stored only as a hash and an unlisted tool name as `unlisted_tool` plus a hash. `actor_id` must fully match `[A-Za-z0-9_.:-]`, 64 characters at most. Job receipts carry before/after status **and** before/after revision. Traces hold ids, hashes and counts. |
| retrieve | `retrieve` | `investigation.retrieve` | R | query text passes the PII gate |
| replay / verify / export | `replay`, `verify`, `export` | `investigation.replay`, `investigation.export` | R | replay records nothing |
| review | `review` | none (refused with a receipt) | W | human only; bound to `finding_hash` |

Always refused for every principal, with a receipt: `live_fetch`,
`deanonymize`, `identify_person`, `monitor_target`, `export_raw_sources`,
`bulk_attribution`, `contact_subject`.

Tool limits: `max_depth` 1–8 (default 4), `max_expansions` 1–50,000 (default
5,000), retrieval `limit` 1–100. Requests above a cap are refused, not clamped.

**Identity limitation:** the CLI and the in-process adapter cannot
authenticate anyone. `--actor-id` is a label. Human-only actions stay human-only
because the agent adapter always acts as `kind=agent` and has no review tool. That
is a separation of interfaces, not authentication. A shared or hosted deployment
would need real principals, per-case grants and expiry.

## Benchmarks and reference answers

Local runtime on one Windows 10 machine, Python 3.11.15, synthetic graphs (one
ledger per organization, about 3 outgoing transfers each, one source per
assertion), 200 random (from, to) pairs per size with `max_depth` 6. Not hosted
or production numbers. Full output:
`docs/evidence/investigative-assistant/benchmark.json`. Rerun:
`python -m osint_forge.investigation bench --sizes 200,2000,10000 --queries 200`.

| Orgs | Sources | Ingest s | Path p50/p95 ms | Answer p50/p95 ms | Retrieval p50/p95 ms | Durable job ms | Outcome mix (200 queries) |
|---:|---:|---:|---:|---:|---:|---:|---|
| 200 | 799 | 0.40 | 0.09 / 0.23 | 0.25 / 0.46 | 0.05 / 0.09 | 65 | 178 path found, 20 depth limit, 2 same org |
| 2,000 | 7,997 | 4.62 | 0.55 / 1.00 | 0.55 / 1.10 | 0.06 / 0.11 | 74 | 63 path found, 136 depth limit, 1 same org |
| 10,000 | 39,993 | 24.30 | 1.00 / 1.60 | 0.85 / 1.45 | 0.06 / 0.11 | 71 | 22 path found, 178 depth limit |

**Read the mix before the latency.** At 10,000 organizations most random pairs
are more than 6 hops apart, so 178 of 200 queries end `limit_reached`. Their cost
is bounded by the depth limit. `answer_p50_ms_by_status` in the JSON splits
answer time by outcome. Run-to-run variance on this machine is large. Across runs
of the final code under different background load, ingest of the 10,000-org case
took 12–24 s and a durable job took about 45–175 ms. Read single figures as one
sample. This workload does not measure paths longer than 6 hops or
graphs denser than about 3 transfers per organization.

The first benchmark run found two O(n) costs: a per-answer evidence digest and
unindexed retrieval. At 10,000 organizations, answer p50 was 396 ms and
retrieval p50 471 ms. Caching the digest and adding registry, holder and
per-field indexes fixed both. Ingest time is mostly the PII scan (one pass per
source). A durable job is mostly SQLite commits: each step commits a
lease-and-cancel check before and after it runs, which is the price of the
fencing added after review. A later
benchmark run also found that a pair with the same organization on both ends
crashed the composer; it is now a `same_entity` result.

Reference answers: all 6 fixture questions and all 5 retrieval queries match the
answers recorded in the fixture (`reference_accuracy` = 1.0 / 1.0).

| Q | Question | Expected |
|---|---|---|
| Q1 | Funds path Harbor Relief Foundation → Coastal Supply Corporation | `supported_with_conflicts`: ACCT-A1 → ACCT-B1 → ACCT-C1. The amount conflicts (80,000 in the ledger vs 95,000 in the news item and its copy). The hop has 2 independent sources, not 3. Dead end ACCT-E1. |
| Q2 | Funds path → Coastal Supplies Corp (different registry id) | `unverified_claim`: no path. The forum rumor is not attributed. A tampered quote (AS-13) and a PII-blocked tip (AS-12) are listed as excluded evidence. |
| Q3 | Funds path → an organization not in the case | `no_evidence` / `unknown_entity`: answered as unknown, not "no". |
| Q4 | Outflows of Delta Shipping Company | `no_evidence` / `no_outgoing_transfers`: dead end. |
| Q5 | Q1 with `max_depth=1` | `limit_reached`: inconclusive. |
| Q6 | Resolve "Coastal Supply Corp." | `possible_match` (ORG-C, ORG-D). Not merged; needs review. |

## Scope and limits

* Fixture and synthetic data only. Every name, registry number, ledger and domain is invented.
* No model or provider is called. The "assistant" is a deterministic pipeline, so these results say nothing about LLM behavior. Planning is a fixed four-step pipeline, not model planning.
* Retrieval is lexical TF-IDF plus exact filters. No embeddings or vector store (see `experiments/vector_memory` for the separate spike).
* Extraction is not automated. Case files carry structured assertions with quotes; the system verifies quotes and does not extract them.
* Binding a field to its quote is lexical, and the accepted fixture format is narrow on purpose. Each ledger must be named exactly once as a complete identifier (`ACCT-A1` does not match inside `ACCT-A10`), sender before receiver, with a transfer verb (`paid`, `transferred`, `sent`, `funded`, `granted`, `wired`, `moved`) between them. Amounts must be unsigned plain digits with no separators, matching a whole token (`120000`, not `120,000`; `120000` does not match inside `120000.75`, `-120000` or `120000e3`). Dates and registry ids must appear verbatim. Passive phrasing ("B received from A") and quotes that repeat a party are rejected rather than guessed. The check does not parse the sentence, so keep each quote to one fact.
* Stores created by the first commit of this slice (schema v1) are migrated on open to v2. The migration adds the lease and receipt-revision columns and re-derives request hashes as case + question, so same-key retries of older jobs still replay. It re-reads the version under the write lock, so concurrent opens migrate once. A store that claims v2 but lacks a required column is refused at open (exit 4) rather than failing on its first write. Migration is forward-only.
* Findings carry `engine_version` (now `3`). `replay` of a finding produced by an older engine returns `match: false, reason: engine_version_mismatch` instead of a misleading hash comparison. The stored finding, its hash and any review stay as recorded; to re-derive one, ask again under a new key.
* Case ids may not start with `job-`; that namespace is reserved for job ids so receipt targets never collide.
* A path may pass through a ledger with no attributed holder (`path_entities` holds `null` there). Its hops must still be cited; both endpoints must be attributed.
* An unexpected error inside a step fails the job with `internal_error` instead of leaving it `running`. Only a killed process leaves a job for `recover`.
* Concurrency is single-node SQLite with lease-token fencing. A worker that loses its lease stops at its next checkpoint, so a step already in flight still finishes its local computation; its output is then discarded.
* Single-node SQLite. One writer at a time. No multi-tenant isolation.
* Idempotency keys never expire, and there is no Undo. A review decision is final; a changed case needs a new `case_id`.
* Fault injection (`faults=`) is an in-process test hook and is not exposed in the CLI.
