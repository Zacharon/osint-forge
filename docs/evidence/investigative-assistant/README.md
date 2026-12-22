# Evidence: investigative assistant slice (2026-11-27)

Built on `8e9a09b` and published later as one squashed commit. The revision ids
below (`9fb25bf`, `6ef357d`, `530f680`) are local development revisions that show
which version each review read. They are not in the public history.
Design and runbook: [docs/INVESTIGATIVE_ASSISTANT.md](../../INVESTIGATIVE_ASSISTANT.md).

## Evidence classes

| Class | What was run | Result |
|---|---|---|
| Static | Source read of the new package against the existing PII gate, ancestry and schema validators | done |
| Local runtime | `python -m pytest -q tests/test_investigative_assistant.py` on Python 3.11.15 | 70 passed, 6 subtests |
| Local runtime | Full suite: `pytest -q` (3.11.15) and `python -m unittest discover -s tests` (3.14.5) | all pass; PostgreSQL tests skipped (no `FORGE_TEST_DATABASE_URL`) |
| Local runtime | `operator_smoke.py` (22 real CLI subprocess steps) | 22/22 expected exit codes; [transcript](operator_smoke_transcript.json) |
| Local runtime | `bench --sizes 200,2000,10000 --queries 200` | [benchmark.json](benchmark.json) |
| Independent review | GPT-6.2 Sol (high), read-only, on `9fb25bf` | 12 confirmed defects, all fixed with regression tests; see below |
| Independent recheck | Fresh GPT-6.2 Sol (high), read-only, on `6ef357d` | 6 FIXED, 6 PARTIAL, 9 new findings; all addressed with regression tests; see below |
| Independent recheck 2 | Fresh GPT-6.2 Sol (high), read-only, on `530f680` | 4 FIXED, 6 PARTIAL, 8 new findings; all addressed with regression tests; see below |
| Independent recheck 3 | on the final commit | **NOT RUN** (see gates) |
| Model / provider | none: the pipeline calls no model | NOT RUN (not applicable to this slice) |
| Hosted | none | NOT RUN |
| Human / real user | none | NOT RUN |

## Falsifying checks (mutation)

Each defense was removed in turn, the acceptance suite was run with `-x`, and the
files were restored byte for byte (checked by hash). All 33 mutations turned the
suite red. The 21 listed here, plus 12 added after the second recheck: holder
quote not re-bound in the verifier, ledger ids matched as substrings, signed
amounts accepted, replay ignoring the engine version, recovery skipping its
claim-time recheck, an unexpected step error stranding a job, a case id taking a
job id, an incomplete schema accepted, a malformed `primary_source_id` accepted,
a malformed citation stored verbatim, `ask` calling every lost claim a replay,
and `retry` raising after an accepted requeue. The migration's
re-read-under-lock is not covered by a mutation, because it needs a true
two-process race.

| Mutation | Suite |
|---|---|
| registry-mismatch rule removed (name-alike merges) | FAIL |
| verbatim-quote check removed, both the sanitize layer and the build layer | FAIL |
| structured fields not bound to the quote | FAIL |
| a party may be named more than once in the quote | FAIL |
| name-only endpoint resolves and starts a search | FAIL |
| blocked source keeps its fields when persisted | FAIL |
| expansion cap drops a path already found | FAIL |
| cancel guard removed | FAIL |
| lease-owner guard removed | FAIL |
| human-only review gate removed | FAIL |
| idempotency ignores the case | FAIL |
| retry skips its in-transaction status check | FAIL |
| recover reports jobs it did not claim | FAIL |
| schema migration skipped | FAIL |
| resume re-runs completed steps | FAIL |
| copies counted as independent corroboration | FAIL |
| a declared primary not linked to its derivatives | FAIL |
| actor id accepts a trailing newline | FAIL |
| CLI ingests before gating the question | FAIL |
| verifier ignores hop direction | FAIL |
| verifier skips holder evidence | FAIL |

Two of these were first MISSED: the hop-direction check was masked by the holder
check, and the repeated-party check was masked by the transfer-verb check. The
tests were tightened until each check is the only one that catches its mutation.
The verbatim-quote check is now enforced in two layers, so its mutation removes both.

## Independent review findings

Reviewer: GPT-6.2 Sol, high effort, read-only, on its own checkout of `9fb25bf`.
It ran the targeted suite (31), full discovery (200, 25 skipped), the smoke
driver and the benchmark. It confirmed the declared-principal role checks, and
reported 12 defects. The author reproduced each one as a failing test before fixing it.

| Finding | Fix | Regression test |
|---|---|---|
| A denied CLI `ask` still ingested the case | `check_question` gates before any implicit ingest | `test_denied_cli_ask_does_not_ingest_first` |
| A name-only endpoint started a path search | Endpoints resolve only by registry id; names return candidates | `test_name_only_endpoint_does_not_start_a_path_search` |
| Structured amount, date or direction was not checked against the quote | `_fields_bound_to_quote` rejects with `structured_fields_not_in_quote` | `test_structured_fields_must_be_in_the_quote` |
| Export overcounted corroboration (context counted; `primary_source_id` dropped) | Per-finding count from supporting sources only; ancestry gets `primary_source_id` | `test_export_counts_only_independent_supporting_sources` |
| The expansion cap discarded a path already discovered | Targets checked before leaving the capped loop | `test_expansion_cap_keeps_a_discovered_path` |
| Pre-marked blocked sources, entity citations and extra case fields survived ingest | Allowlist rebuild, quote hashes, only graph fields persisted | `test_blocked_and_rejected_material_never_reaches_sqlite` |
| Receipts kept caller text | Summary-field allowlist, hashed refused input, `unlisted_tool` code, `actor_id` pattern | `test_receipts_and_traces_keep_no_caller_text` |
| Idempotency ignored the case; a racing insert raised `IntegrityError` | Hash binds case + question; lookup and insert in one transaction; retry on integrity error | `test_idempotency_key_is_bound_to_the_case`, `test_concurrent_insert_returns_the_original_job` |
| A second worker's outcome and review were overwritten by the first | Lease-token claim; every checkpoint and final write is guarded | `test_a_worker_that_lost_its_lease_cannot_overwrite_the_review`, `test_a_job_with_a_live_lease_is_not_run_twice` |
| Cancel during backoff or after the last step allowed more work | Cancel checked before every attempt, after each step and before completion | `test_cancel_during_retry_backoff_stops_further_attempts`, `test_cancel_after_the_last_step_wins` |
| The transition to `running` had no receipt | `start_job` / `resume_job` receipts in the claim transaction | `test_starting_a_job_writes_a_receipt` |
| The verifier rejected valid outflows and accepted reversed paths | Kind-specific checks, directed hops, endpoint citations | `test_verifier_checks_direction_kind_and_endpoints` |

The review's doc points were also addressed: the benchmark now reports its
outcome mix and per-status latency, and the runbook states the narrower
guarantees. A later benchmark run found one more defect itself (same
organization on both ends crashed the composer), fixed by
`test_same_entity_on_both_ends_is_not_a_path`. A fresh different-provider recheck
of the fix commit is recorded below.

### Recheck of `6ef357d`

A fresh GPT-6.2 Sol (high) reviewer, read-only on its own checkout, ran the
targeted suite (47), full discovery (216, 25 skipped), smoke (22) and the
benchmark. It marked prior items 1, 2, 5, 9, 10 and 11 FIXED, and items 3, 4,
6, 7, 8 and 12 PARTIAL, and it raised nine new findings. The author reproduced
each one as a failing test before fixing it.

| Finding | Fix | Regression test |
|---|---|---|
| F1 Concurrent retry could reopen an approved job | Status re-read inside the retry transaction | `test_retry_rechecks_status_inside_its_transaction` |
| F2 A v1 store lacked `lease_owner` and kept old key hashes | `PRAGMA user_version` migration: columns added, request hashes backfilled | `test_a_database_from_the_first_commit_is_migrated` |
| F3 `120000` matched inside `120000.75`; a preface could flip direction | Whole plain-digit tokens; each party exactly once; transfer verb between | `test_amount_prefix_and_repeated_party_are_rejected` |
| F4 Reason text, caller hashes, title and rejected quotes reached SQLite; a hash changed on rebuild | Per-record allowlists, fixed reason codes, validated hashes, title scan, `quote_status` marker; sanitize is idempotent | `test_persisted_case_holds_no_caller_free_text_and_rebuild_is_stable` |
| F5 A primary and its derivatives counted twice | Union of declared `primary_source_id` with the cited primary | `test_declared_primary_and_its_derivatives_count_once` |
| F6 Verifier passed missing holder evidence and empty outflows | Citations tied to case assertions; `controls` required per ledger; outflows need edges and an endpoint citation | `test_verifier_requires_holder_and_edge_evidence`, tightened direction test |
| F7 A superseded worker logged a retry; recovery over-reported | Guarded retry trace; `recover` reports only claimed jobs | `test_superseded_worker_writes_no_retry_trace_after_takeover`, `test_recover_reports_only_jobs_it_actually_resumed` |
| F8 Same-key `ask` raised when another worker held the job | Returns the current job state as a replay | `test_same_key_ask_returns_the_job_when_another_worker_holds_it` |
| F9 Trailing-newline actor ids; uncaught bad actor; empty key ingested first | `fullmatch`; principal built inside the CLI handler; key checked before ingest | `test_actor_and_key_validation` |
| Gate 7: receipts lacked revisions | `before_revision` / `after_revision` on job receipts | `test_job_receipts_carry_before_and_after_revisions` |

### Second recheck of `530f680`

A fresh GPT-6.2 Sol (high) reviewer marked F1, F5, F8 and F9 FIXED, and F2, F3,
F4, F6, F7 and the gate-7 revisions PARTIAL. It raised eight new findings and
judged gates 5 and 7 "PASS local" unsupported. Each was reproduced as a failing
test, then fixed:

| Finding | Fix | Regression test |
|---|---|---|
| Verifier accepted a holder or hop its own quote did not state | Each fact is re-bound to the named assertion's own quote (whole-token ledger, verb, order, holder name) | `test_verifier_rebinds_each_fact_to_its_own_quote` |
| Verifier rejected a path through an unattributed ledger | Intermediate `null` holders allowed; endpoints must be attributed | `test_verifier_accepts_an_unattributed_intermediate_ledger` |
| A case receipt was attributed to a job with the same id | `job-` prefix reserved for job ids | `test_case_ids_cannot_collide_with_job_ids` |
| Upgraded v1 findings silently failed replay | `engine_version` on findings; replay reports `engine_version_mismatch` and keeps the record | `test_replay_reports_an_engine_version_mismatch` |
| Malformed `primary_source_id` stranded a job in `running` | Validated at ingest; unexpected step errors now fail the job with `internal_error` | `test_malformed_ancestry_metadata_is_refused_at_ingest`, `test_an_unexpected_step_error_fails_the_job_instead_of_stranding_it` |
| `ACCT-A1` vs `ACCT-A10`, and `-120000` / `120000e3` amounts | Whole-identifier spans; signed and exponent forms rejected | `test_ledger_ids_and_amounts_match_as_whole_tokens` |
| Migration could repeat under contention; an incomplete v2 store opened; WAL setup `SQLITE_BUSY` | Version re-read under the lock; required columns checked at open; WAL switch retried | `test_an_incomplete_v2_store_is_refused_at_open` (the two-process race is not unit-tested) |
| `ask` replay flag, accepted-retry conflict, stale recovery scan | The flag reflects only the submission; `retry` returns current state; recovery re-checks under the claim lock | `test_ask_keeps_the_submission_replay_flag`, `test_retry_that_loses_its_claim_returns_current_state`, `test_recover_does_not_start_a_requeued_job` |
| F4 residual: a non-object citation persisted verbatim | Malformed citations stored as missing | `test_a_malformed_citation_is_never_stored_verbatim` |

A third different-provider pass on the final commit was **not run**. Each of
the three passes so far found new edge-case defects, each narrower than the
last. The fixes after the second recheck are verified only by the author's own
regression and mutation tests, so the gates below do not claim independent
confirmation.

## Readiness gates

| Gate | Verdict | Evidence |
|---|---|---|
| 1 Shared capabilities | PASS | CLI and `AgentToolAdapter` call the same `InvestigationService` methods; `test_agent_and_human_paths_share_commands_and_state` and `test_cli_human_path_runs_the_same_question` compare `finding_hash`. |
| 2 Shared state | PASS | One SQLite store. Jobs written by agent, library or CLI are read back after reopen and from another process (`test_restart_recovers…`, `test_independent_replay_in_a_fresh_process`). |
| 3 Scoped authority | PARTIAL | Principal kind is enforced: review and ingest are human-only, agents may cancel or retry only their own jobs, idempotency is scoped per principal, forbidden actions are refused with receipts. **No authentication, per-case grants or expiry**; `actor_id` is a label. |
| 4 Human usability | PASS (CLI) | Works with no AI at all, gives JSON output with stable exit codes and readable errors, and has a runbook. No graphical view. |
| 5 Visible supervision | PARTIAL (local tests pass; not independently rechecked) | `status`, `trace`, `receipts`; cancel stops further attempts and completion; a superseded worker writes nothing after takeover; `recover` re-checks each candidate under the claim lock and reports only what it resumed; human takeover of agent jobs; human-only review. Independent reviewers found gaps in this gate at `9fb25bf`, `6ef357d` and `530f680`. |
| 6 Safe recovery | PARTIAL | Same key + case + question returns one job, including under a racing insert or a worker already holding it; any mismatch refuses; concurrent retries cannot reopen a decision; a stale review hash conflicts; lease fencing stops a superseded worker; unexpected step errors fail the job instead of stranding it; v1 stores migrate, and replay of v1 findings reports an engine mismatch. **Idempotency keys never expire**, so expiry behavior is undefined and untested; there is no Undo; migration is forward-only; the concurrent-migration race is not unit-tested. |
| 7 Receipts | PARTIAL (local tests pass; not independently rechecked) | Each receipt commits with its state change (`test_state_and_receipt_commit_together`); every job transition, including `running`, has one with before/after status and before/after revision; case and job targets cannot collide; summaries are allowlisted; actor ids are fully validated. Receipts written before migration keep null revisions. Independent reviewers found gaps at `9fb25bf`, `6ef357d` and `530f680`. |

Gates 3, 5, 6 and 7 are PARTIAL, so this is a **bounded local candidate**, not a
completed feature.
