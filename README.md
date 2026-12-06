# ple-agent-harness

Autonomous agent harness for Google x Kaggle "Agent Harness on Physical-Engineering's Last Exam" (PLE). It speaks the official PLE serve protocol v1 and declares `google-cloud/claude-opus-5-5` in `submission.yaml`. It is a benchmark tool: its outputs are not engineering approval and need review by qualified licensed engineers before any real-world use.

## Architecture

```
Evaluator
  | WebSocket (official PLE serve protocol v1)
  v
serve.py ── taskbridge.py (protocol adapter: frames, request ids, ≤ 8 concurrent requests,
  |                        exec / read_file / write_file / task-MCP HTTP, cancel, done/error)
  v
harness.py (controller)
  ├─ agent/state.py         state machine, phase budget, RUN_RECORD metrics
  ├─ agent/disciplines.py   classifier + structural/civil/electrical/mechanical checklists
  ├─ agent/tools.py         python, search_docs, evidence, plan, check_deliverables
  ├─ agent/evidence.py      evidence ledger schema (host side)
  ├─ agent/verification.py  reviewer brief, repair messages, deliverable reconciliation
  ├─ prompts/system.md, prompts/reviewer.md
  └─ model_client.py        model adapter + base tool loop (official custom-openai reference)
        └─► declared model through the egress proxy (MODEL_BASE_URL / MODEL_API_KEY / MODEL_NAME)

Isolated task container (reached only through the protocol)
  └─ pleutil.py, copied in at start: inventory + manifest.json, text extraction, revision clues,
     search, unit-checked math (Q, u), evidence ledger (evidence.jsonl), format checks (checks.json)
```

### State machine

`RECEIVED → INVENTORIED → EVIDENCE_READY → PLANNED → EXECUTING → VERIFYING → DELIVERABLES_READY → FINALIZED`; any state may record `BLOCKED` (missing input or tool). Transitions are logged to the evaluator (`state …`). Verification can send the agent back to `EXECUTING` for repair.

| Phase (share of budget it should end by) | What drives it |
|---|---|
| Inventory (5 %) | `pleutil.py inventory`: manifest of every file (path, type, size, revision/date clues, extraction status, stale-name flag), possible revision sets, extracted text under the work folder. Skipped on tasks under 15 min. |
| Evidence + plan (20 %) | `evidence` tool / `cite()`: claim, value, units, source, location, revision, status (verified / conflicting / uncertain), notes. `plan`: per-deliverable checklist (path, format, parts, evidence, action, validation rule). Nudge if no plan by 20 %. |
| Execution (75 %) | `python` scripts with unit-checked math, office/CAD formats written by code, task MCP tools. Checkpoint at step 45 or 30 % time: missing deliverables → write a complete first version now. Nudge to verify at 75 %. |
| Verification + repair (95 %) | Read-only reviewer agent (≤ 40 tool calls, ≤ 35 % of time left, ≤ `REVIEW_ROUNDS`=2 rounds, tasks ≥ 30 min) returns `VERDICT: PASS/FIX`; then a deterministic reconciliation of every deliverable named in the task (all tasks), one repair round if something is missing, empty or broken. |
| Packaging (100 %) | Final summary (deliverables, key results with units, sources, assumptions, licensed-review note). A final message is always sent, also on harness errors. |

Invariant: no `done` before deliverable reconciliation has run (the controller's verification pass), unless time runs out.

Control: hard budget `HARNESS_BUDGET_MIN` (default 330 min, under the 6 h limit); streaming with a finish margin; retries on 408/409/429/5xx honouring `Retry-After` (a daily-quota 429 ends gracefully; an unchanged 400 is never retried); context compaction re-attaches the plan and ledger. Every task ends with a metrics-only `RUN_RECORD` log line (elapsed, states, model calls, tokens incl. cache reads, tool calls/errors, evidence entries, reviews and verdicts, checks passed/failed, disciplines, final status): no task content.

### Files

| File | Role |
|---|---|
| `serve.py` | Starts the WebSocket server on `0.0.0.0:$PORT` via `taskbridge.run(harness.solve)`. |
| `taskbridge.py` | Official protocol bridge (Apache-2.0, Google), unchanged. |
| `harness.py` | Controller: subclasses `model_client.Agent` and `MCPServer` (MCP session re-init). |
| `model_client.py` | Official `custom-openai` loop (Apache-2.0, Google), code unchanged: model client, streaming, provider fields, compaction, output-limit recovery, MCP discovery. |
| `agent/` | `state.py`, `disciplines.py`, `tools.py`, `evidence.py`, `verification.py`. |
| `prompts/` | `system.md` (agent contract), `reviewer.md` (checking engineer). |
| `pleutil.py` | Container-side toolkit; one standard-library file so it can be copied into any task image. |
| `tests/unit/` | Units, evidence schema, revision clues, discipline classifier, verification helpers, state machine. |
| `tests/protocol/mock_smoke.py` | Docker-free end-to-end run with a fake session and scripted model (429 + Retry-After, reviewer pass, reconciliation repair, RUN_RECORD). |

## Mapping to the design documents

| Spec / brief module | Here |
|---|---|
| Protocol adapter (`src/protocol/`, `taskbridge.py`) | `taskbridge.py` (official) + `serve.py` |
| Orchestrator / controller, state, budget | `harness.py`, `agent/state.py` |
| Model client, retries, context | `model_client.py` (+ backoff in `harness.py`) |
| Workspace inventory, extractors, evidence, revisions | `pleutil.py` (container side), `agent/evidence.py` |
| Tool router, shell/file/MCP tools | `model_client.py` tools + `agent/tools.py` |
| Discipline adapters | `agent/disciplines.py` |
| QA: deliverables, calculations, consistency, final audit | `agent/verification.py`, reviewer, `pleutil.py check` |
| Prompts | `prompts/` |
| `artifacts/` | written by the official `eval/run.py` (not yet: see below) |

Deliberate differences: the wire protocol is the official `taskbridge.py`, not a re-implementation (the spec itself forbids inventing one); the container-side tools are one file (`pleutil.py`) rather than `workspace/*.py`, because they are copied into each task image; working files (manifest, evidence, checks) stay in the harness work folder (`/tmp/ple_work`), not `.agent/` beside the deliverables, so graded folders hold only deliverables.

## CI

- `kit-check` (pull requests and manual): compile, unit tests, mock protocol smoke test, then the official `kit check --cancel-test` with the model swapped to AI Studio `gemini/gemini-3.8-flash` (local check only; retried on transient 503). Build, model, listen, smoke, mcp and cancel must PASS; `artifacts` warns until a submission run is exported.
- `dev-eval` (manual): runs dev tasks on AI Studio Gemini. The 2-CPU/7 GB GitHub runner cannot start tasks that request 4 CPUs/8 GB, so the workflow downloads the tasks and rewrites `cpus = 2`, `memory_mb = 4096` in each `task.toml` (dev only: this changes task digests, so these runs are never exported as submission artifacts), frees runner disk, passes `HARNESS_BUDGET_MIN=150`, and collects `run-records.jsonl`.

## Licence

MIT for this repository's own code. `model_client.py` and `taskbridge.py` are Apache-2.0 (Google LLC), kept with their headers.
