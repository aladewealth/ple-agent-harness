# ple-agent-harness

Autonomous agent harness for Google x Kaggle "Agent Harness on Physical-Engineering's Last Exam" (PLE). It speaks the PLE serve protocol v1 and runs on `google-cloud/claude-opus-5-5` (`submission.yaml`).

## Architecture

```
evaluator ──ws──► serve.py (Agent) ──► core.py loop ──► model (OpenAI Chat Completions)
                    │                     │
                    │                     └─ bash / read_file / write_file / edit_file, task MCP tools
                    ├─ setup: copies pleutil.py into the task container, indexes documents
                    ├─ engineering tools: python, search_docs, evidence, plan, check_deliverables
                    ├─ control: time budget, checkpoint nudge, 429/5xx backoff, compaction state
                    └─ review: read-only checking-engineer agent, ≤ 2 repair rounds
```

| File | Role |
|---|---|
| `taskbridge.py` | Official PLE protocol bridge (Apache-2.0, Google): session, exec/read/write in the task container, MCP client, cancellation. Unchanged. |
| `core.py` | Official `custom-openai` reference loop (Apache-2.0, Google): streaming, provider-field round-tripping, context compaction, output-limit recovery, MCP discovery (direct functions or `mcp_find`/`mcp_call`). Unchanged; `serve.py` extends it. |
| `serve.py` | The harness. Subclasses `core.Agent` and `core.MCPServer`. |
| `pleutil.py` | Runs inside the task container: document inventory and text extraction (PDF, DOCX, XLSX, DXF, IFC, text) with superseded/archived flags, regex search, unit-checked math (`Q`, `u`), the `cite()` evidence ledger, and deliverable format checks (zip members, workbook sheets/headers, PDF pages, DXF layers). |
| `tests/mock_smoke.py` | Docker-free smoke test: a fake session that runs commands locally and a scripted fake model (including a 429 with Retry-After and a reviewer pass). |

### How a task runs

1. **MCP.** Every task MCP server is initialized and its tools listed; sessions re-initialize once on expiry.
2. **Inventory.** On tasks of 15 min or more, `pleutil.py inventory` indexes every project document and extracts text to the work folder; the index (≤ 24k chars) and deliverable paths guessed from the instruction go into the first message.
3. **Work loop** (`core.py`) with the engineering prompt: orient on governing documents, `plan` the deliverables, deliver a complete first version early, compute everything in `python` with units, record inputs/results in the `evidence` ledger, check like a reviewer.
4. **Control.** A hard budget (`HARNESS_BUDGET_MIN`, default 330 min, under the 6 h limit); a one-time checkpoint (step 45 or 30 % of time) that runs `check_deliverables` and nudges if files are missing; retries on 408/409/429/5xx honouring `Retry-After` (a daily-quota 429 ends the run gracefully); plan and ledger re-attached after compaction.
5. **Review.** When the agent answers, a read-only reviewer agent (≤ 40 tool calls, ≤ 35 % of remaining time) checks deliverables, requirements, numbers and sources, and returns `VERDICT: PASS/FIX`. Defects go back to the agent for repair, at most `REVIEW_ROUNDS` (2) times, only on tasks ≥ 30 min with ≥ 20 min left.
6. **Final message.** Always sent: on any harness error, the last summary plus a deliverables-on-disk check.

Environment (all optional, via `env:` in `submission.yaml`): `HARNESS_BUDGET_MIN`, `REVIEW_ROUNDS`, and `core.py`'s `MAX_OUTPUT_TOKENS`, `COMPACT_AT_TOKENS`, `REASONING_EFFORT`.

## CI

- `kit-check` (pull requests and manual): compile + mock smoke test, then the official `kit check --cancel-test` with the model swapped to AI Studio `gemini/gemini-3.8-flash` (local check only). Every harness stage (build, model, listen, smoke, mcp, cancel) must PASS; `artifacts` warns until a dev run is exported.
- `dev-eval` (manual): runs dev tasks on AI Studio Gemini. The 2-CPU/7 GB GitHub runner cannot start tasks that request 4 CPUs/8 GB, so the workflow downloads the tasks and rewrites `cpus = 2`, `memory_mb = 4096` in each `task.toml` (dev only: this changes task digests, so these runs are never exported as submission artifacts), frees runner disk, and passes `HARNESS_BUDGET_MIN=150`.

## Licence

MIT for this repository's own code. `core.py` and `taskbridge.py` are Apache-2.0 (Google LLC), kept with their headers.
