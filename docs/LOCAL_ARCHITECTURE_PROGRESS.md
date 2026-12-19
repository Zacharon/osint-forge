# OSINT Forge local architecture progress

Worktree branch `arch/normalize-20261127`, base `8e9a09bb6099a1f487903d32d13c8ded91a5573e`. The canonical `main` checkout was clean at that same base before migration work. The common Git directory belongs to the canonical repository. No branch from another checkout was imported. See the [architecture map](LOCAL_ARCHITECTURE_MAP.md) for traced and inventory-only coverage.

## Architecture decisions

### 1. Derive automatic selection from visible results

`render()` is called on initial load, search input, and the source, time, confidence, and event-type controls. It already produces one filtered array. Removing the unfiltered fallback preserves first-match selection and clears the two inspector fields on an empty result. Disabling the entire inspector would remove explicit evidence, claim, and agent interactions. Keeping stale selection or adding a second selection store would confuse the empty view and introduce more state.

This changes local presentation only. The existing HTML IDs, filters, sample records, browser entry point, explicit selection handlers, and public APIs keep their contracts. Filtering continues to reset a manually selected claim or agent. The page has no saved user data or actor permissions for this action.

### 2. Use one public error message

The `window` error callback only needs to reveal `errorState`. Deleting the dynamic assignment removes the path from a raw error message to visible page text. An HTML-owned message gives a reload action. Deleting the banner would leave the user without feedback. Pattern-based redaction would retain a channel for arbitrary exception text and require a new coverage boundary.

This is a presentation change to an existing listener. It does not add a logger or change the existing browser console path. The Node check covers a synthetic dispatched event. It does not cover script-load timing, error types outside this existing listener, or a device or real browser.

## Progress and verification

| Round | Falsifiable baseline | After | Review and local change |
| --- | --- | --- | --- |
| Empty results | New `node --test tests/test_dashboard_presentation.cjs` failed with exit 1. A search with zero matches still displayed `evt-001` in the inspector. | Exit 0. Initial load selects the first fixture, the empty view clears both inspector fields, and clearing search restores the first match. | Independent Claude Opus 5.5 review was bounded VERIFIED. The reviewer reran baseline, candidate, and six behavior mutants. Commit `fbade7fc499b3de29faa57bc42a0ddedc41894b4`. |
| Error banner | Same command with the second test failed with exit 1. The inert error path replaced the banner copy. | Exit 0. The banner becomes visible with the static message. The empty-results test remains green. | Initial independent Claude Opus 5.5 review PARTIAL. Fresh independent Claude Opus 5.5 recheck was bounded VERIFIED after three test gaps were repaired. Commit `071e59f9edcb539ef844215bb1bd81d9a7178410`. |

Additional checks used `node --check osint_forge/dashboard/app.js`, `git diff --check`, and `py -V:Astral/CPython3.11.15 -B -m unittest discover -s tests -p test_dashboard_scaffold.py -v`. Node syntax and whitespace checks passed, and the two Python scaffold tests passed. An in-memory extension of the Node test also passed a source and confidence filter sequence that moves from one match to zero and back. Run the two tracked handler regressions with `node --test tests/test_dashboard_presentation.cjs` from the repository root. They use Node's standard library.

Read-only adapter conformance ran separately with `py -V:Astral/CPython3.11.15 -B -m unittest discover -s tests -p test_shared_contract.py -v`. All 16 synthetic tests passed. The external-contract class skipped because the trusted real contract was not selected. The default Windows `python` launcher failed to run a module in this sandbox. The explicit Python 3.11 interpreter ran the reported Python checks successfully.

The unattended-loop records are in ignored `runs/architecture-20261127/` output. Both implementation rounds passed on the first repair attempt after red baselines. The first round's freeze was checked before its commit. Round two revises two of the first round's files and reruns its test. The independent error review found that the initial test missed markup assignment, default error cancellation, and a banner visible at load. The focused checker, `node runs/architecture-20261127/verify-error-guards.cjs`, initially accepted those three variants. Its first retry failed to recognize the Node reporter output. Selecting TAP made the second retry report all three variants rejected by the revised regression. Each variant runs in memory with the inert fixture marker.

The patches maintain two existing fixture-only UI paths. There are no new business commands or agent capabilities, persistent state changes, authorization rules, or externally observable actions. The tests invoke the same callbacks as the existing human controls in a DOM double. A real browser, keyboard, and human acceptance were not exercised. Full Python CI, PostgreSQL, hosted environments, operational feeds, and owner acceptance were outside these checks.

The final reviewer confirmed the original error regression and focused negative variants, checked that the current listener never reads the event, and found no required fixes. Their report also identified limits of the DOM double. The test would miss diagnostic detail added through children, a tooltip, or a data attribute, and the double models a single listener per event type. The current handler only reveals the banner. The patch adds no behavior for failures before the listener registers or for rejected promises.

## Optimization task pool

| Priority | Opportunity | Prerequisite or reason to hold |
| --- | --- | --- |
| 1 | Run a real-browser fixture smoke with search and a dropdown combination. | The tracked handler test covers initial load and search. An in-memory smoke also covers source and confidence inputs. Actual browser events, keyboard interactions, and layout remain unobserved. |
| 2 | Make the fixture dashboard's sample status and metric availability explicit. The cluster count is hard-coded, and the empty confidence readout reports `0%`. | Agree which fields are meaningful demo metrics. A cluster definition or operational measurement is outside this scope. An offline check should distinguish absent measurements from an observed zero. |
| 3 | Make the Node handler check part of an automatic check target. | Confirm the intended CI target and Node version. Keep the current standalone command available without changing the Python runtime contract. |
| Hold | Reconcile the tracked Floorplan and any broader dependency-cycle findings. | Review non-operational scope first. The shipped Floorplan names its older source revision; this pass supplies a bounded supplement. |
| Hold | Consolidate mission/ontology presentations, broaden scanner behavior, or change ledger trust semantics. | Existing consumers or trust contracts differ. A separate bounded brief must name compatibility evidence and authority. Live data and private records remain excluded. |

No major or breaking architecture decision was made. The canonical project state already records the shared-adapter merge and owner acceptance remains pending. The branch makes no claim about parallel unpublished work, project-wide cycle freedom, or production readiness.
