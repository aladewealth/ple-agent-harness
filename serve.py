"""ple-agent-harness: an engineering-rigor agent for PLE (serve protocol v1).

Built on the official `custom-openai` reference loop (core.py, Apache-2.0,
Google LLC), which supplies streaming, provider-field round-tripping, context
compaction, output-limit recovery and MCP discovery. This file adds:

  1. Workspace inventory: before the first model call, pleutil.py is copied
     into the task container and indexes every project document (PDF, DOCX,
     XLSX, DXF, IFC, text), extracting searchable text and flagging superseded
     or archived files. The index goes into the first prompt.
  2. Task MCP servers: every server the task exposes is initialized, its tool
     catalog listed (direct functions when small, mcp_find/mcp_call when
     large), with session re-initialization on expiry.
  3. Engineering tools: `python` (scripts run in the container with the
     pleutil units library on the path), `search_docs`, `evidence` (a ledger of
     every number's value, unit and source, kept outside the conversation),
     `plan` (deliverable checklist, also kept outside the conversation) and
     `check_deliverables` (format validation of the output files).
  4. Control: a hard time budget well under the 6 h limit, an early-deliverable
     checkpoint, Retry-After aware backoff on 429/5xx, and a graceful final
     message on any failure.
  5. Verification: when the agent says it is done, deterministic deliverable
     checks plus an independent reviewer agent compare the files against the
     task's stated deliverables; real defects go back to the agent for repair
     (at most REVIEW_ROUNDS times, only while time allows).

Environment (all optional): HARNESS_BUDGET_MIN (default 330), REVIEW_ROUNDS
(default 2), plus core.py's MAX_OUTPUT_TOKENS, COMPACT_AT_TOKENS and
REASONING_EFFORT.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shlex
import sys
import time
from typing import Any

import openai

import core
import taskbridge

MODEL = core.MODEL
BUDGET_SEC = float(os.environ.get("HARNESS_BUDGET_MIN", "330")) * 60
REVIEW_ROUNDS = int(os.environ.get("REVIEW_ROUNDS", "2"))
# a review only runs on tasks at least this long, with at least this much left
REVIEW_MIN_TASK_SEC = 1800
REVIEW_MIN_LEFT_SEC = 1200
REVIEW_MAX_STEPS = 40
INVENTORY_MIN_TASK_SEC = 900  # skip the document index on smoke-sized tasks
INDEX_CHARS = 24_000
CHECKPOINT_STEP = 45  # nudge for a first complete deliverable by this step
# Waits between failed model calls; a Retry-After header can lengthen one.
core.RETRY_WAITS = (5, 15, 30, 60, 90, 120, 180, 240, 300)
DAILY_QUOTA = re.compile(r"per.?day|PerDay|daily", re.I)
HERE = os.path.dirname(os.path.abspath(__file__))

SYSTEM = """You are a senior licensed engineer (structural, civil, electrical and mechanical) delivering a real \
project task in a Linux container. Your tools act inside it; bash starts in {workdir}. There is no internet access \
and nothing can be installed. Graders check your deliverable files (and your final answer) against the task's \
requirements and an expert's own analysis.{mcp}

How to work:
1. Orient. Read the task and every brief it points to (task.md, README, specs). The harness already indexed the \
project files and extracted their text to {work}/text/ (use search_docs to grep it, read_file on the extracted .txt \
for whole documents). Note which document governs each topic: prefer the latest issued revision; never use \
superseded, archived, draft or other-project documents as a source, but do note conflicts between issued documents \
and how you resolved them.
2. Plan. Call `plan` with a checklist of every deliverable: exact path, format, and every required sheet, column, \
section, layer, table or field, named exactly as the task names them. Update the plan as items are done.
3. Deliver early. Write a first COMPLETE version of every deliverable (correct paths, names, formats, all required \
parts present, best current values) before deep refinement, then improve it in place. Missing or unreadable files \
score zero; an imperfect complete file earns partial credit.
4. Compute, never guess. Do all arithmetic in code with the `python` tool (numpy/scipy/openpyxl when present; \
`from pleutil import Q, u, cite` is always importable for unit-checked math, e.g. (Q(30,'psf')*Q(20,'ft')).to('plf')). \
Keep inputs, intermediate results and outputs in one script per analysis under {work}/ so you can re-run it after a \
correction. Convert units explicitly and check dimensions. Where a document publishes a worked or verification \
example, reproduce it first and confirm your method matches before trusting it.
5. Evidence. Record every governing input and key result with `evidence` (or cite() in python): value, unit, and \
source document + clause/table/page/cell. Cite those sources in your deliverables. Never invent a document, clause, \
value or standard; if something is truly not given, state the assumption and why it is conservative.
6. Check like the reviewer will. Check results against code limits and acceptance criteria, sanity-check orders of \
magnitude, and make every number agree across all files (schedules, drawings, calculations, narrative). Use \
check_deliverables to confirm each file opens and has the required parts.
7. Task applications: if the task exposes its own tools (email, documents, spreadsheets, CAD, trackers, work \
orders), explore them early: they often hold required inputs, and actions the task asks for (send a reply, close a \
case, open a work package, update a record) must actually be performed with those tools, then verified.
8. Office and binary formats (docx, xlsx, pdf, dxf, ifc, zip) must be produced with code as real files of that \
format. Use exactly the requested file names; when templates are given, start from them and keep their structure.

Time: you have about {minutes} minutes in total; the time left is shown after tool results. Leave time to verify.

When the work is done, answer without calling a tool: a concise summary of each deliverable (path and what it \
contains), the key results with units, the governing sources, assumptions, and any open issue. That answer is \
graded with your files."""

REVIEW_SYSTEM = """You are an independent checking engineer reviewing another engineer's deliverables before they \
are issued. You work in the same Linux container (bash starts in {workdir}; extracted document text is in \
{work}/text/; search_docs greps it). Do NOT modify any deliverable: only read, run checks, and recompute in {work}/ \
scratch scripts.{mcp}

Check, in order of how much each defect would cost:
1. Every required deliverable exists at the exact path, opens, and has every required part named exactly as the task \
names it (files in archives, sheets, columns, sections, layers, tables, fields). Missing parts are the worst defect.
2. Requirements of the task that were not addressed, or actions in the task's applications that were not performed.
3. Wrong numbers: spot-check the key calculations independently in python (inputs from the governing documents, \
units, code limits, acceptance criteria). Check numbers agree across files.
4. Wrong or unsupported sources: superseded or other-project documents used, invented clauses or values.
5. Presentation gaps the task explicitly asks for.

You have at most {steps} tool calls. Then answer without a tool call, in this format:
VERDICT: PASS or FIX
DEFECTS (most costly first; each with file, what is wrong, evidence, and the concrete fix):
1. ...
Report only real, verified defects, not style preferences. If there is nothing material, answer VERDICT: PASS."""

TOOLS_EXTRA = [
    core.tool(
        "python",
        "Run a Python 3 script in the task container (working directory: the"
        " task workdir; `pleutil` with Q/u/cite is importable). The script is"
        " saved under the harness work folder so it can be re-run. Returns"
        " exit code and output.",
        ["code"],
        code={"type": "string", "description": "The full script."},
        filename={
            "type": "string",
            "description": "Optional file name, e.g. wind_loads.py, to keep it.",
        },
        timeout_sec={"type": "integer", "description": "Default 300."},
    ),
    core.tool(
        "search_docs",
        "Regex search (case-insensitive) over the text extracted from every"
        " project document; returns file, page and context for each hit.",
        ["pattern"],
        pattern={"type": "string"},
        max_hits={"type": "integer"},
    ),
    core.tool(
        "evidence",
        "Record governing inputs and key results in the evidence ledger, which"
        " survives context compaction and is shown to the reviewer. action=add"
        " with entries, or action=list.",
        ["action"],
        action={"type": "string", "enum": ["add", "list"]},
        entries={
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "quantity": {"type": "string"},
                    "value": {"type": ["string", "number"]},
                    "unit": {"type": "string"},
                    "source": {
                        "type": "string",
                        "description": "document + clause/table/page/cell, or calc:<script>",
                    },
                    "note": {"type": "string"},
                },
                "required": ["quantity", "value", "unit", "source"],
            },
        },
    ),
    core.tool(
        "plan",
        "Set or update the deliverables checklist and work plan (markdown,"
        " with [ ] / [x] items). Kept outside the conversation, so it survives"
        " context compaction.",
        ["checklist"],
        checklist={"type": "string"},
    ),
    core.tool(
        "check_deliverables",
        "Validate output files: exists, non-empty, opens as its format; lists"
        " zip members, workbook sheets and headers, PDF pages, DXF layers.",
        ["paths"],
        paths={"type": "array", "items": {"type": "string"}},
    ),
]
READ_ONLY_TOOLS = {"bash", "read_file", "python", "search_docs", "check_deliverables",
                   "evidence", "mcp_find"}


def deliverable_hints(instruction: str, workdir: str) -> list[str]:
  """Guesses deliverable paths from the instruction (hints, not rules)."""
  base = workdir
  m = re.search(r"working in `(/[^`]+)`", instruction)
  if m:
    base = m.group(1)
  found: list[str] = []
  for sentence in re.split(r"(?<=[.\n])\s", instruction):
    if not re.search(r"\b(write|save|deliver|produce|create|output|submit)", sentence, re.I):
      continue
    for p in re.findall(r"`([^`\s]+)`", sentence):
      if not re.search(r"\.[A-Za-z0-9]{1,5}$|/$", p) or p.startswith(("http", "-")):
        continue
      if not p.startswith("/"):
        if "/" not in p and not re.search(r"output|deliver", sentence, re.I):
          continue
        p = base.rstrip("/") + "/" + p
      if p not in found:
        found.append(p)
  return found[:20]


class Server(core.MCPServer):
  """An MCP server that re-initializes once when its session expires."""

  async def call(self, name: str, arguments: dict[str, Any]) -> str:
    try:
      return await super().call(name, arguments)
    except (taskbridge.TaskError, RuntimeError) as exc:
      if not re.search(r"session|40[04]|expired|not initiali", str(exc), re.I):
        raise
      self.headers.pop("Mcp-Session-Id", None)
      await self.initialize()
      return await super().call(name, arguments)


core.MCPServer = Server  # connect_mcp() builds servers through this name


class Agent(core.Agent):
  """core.Agent plus inventory, engineering tools, budget and review."""

  def __init__(self, session: taskbridge.Session, work: str = "/tmp/ple_work",
               system: str = SYSTEM, max_steps: int | None = None,
               read_only: bool = False):
    super().__init__(session)
    self.tools = list(core.TOOLS) + list(TOOLS_EXTRA)
    if read_only:
      self.tools = [t for t in self.tools if t["function"]["name"] in READ_ONLY_TOOLS]
    self.work = work
    self.system = system
    self.max_steps = max_steps
    self.read_only = read_only
    self.steps = 0
    self.plan_text = ""
    self.ledger_count = 0
    self.scripts = 0
    self.hints: list[str] = []
    self.checkpointed = False
    self.reviews = 0

  # ---------------------------------------------------------------- setup --
  async def setup(self) -> str:
    """Copies pleutil.py into the container and indexes the documents."""
    probe = await self.session.exec(
        f"mkdir -p {self.work} 2>/dev/null && test -w {self.work} && echo {self.work}"
        " || (mkdir -p \"$HOME/ple_work\" && echo \"$HOME/ple_work\");"
        " command -v python3 >/dev/null && echo HAVE_PY", 30)
    lines = (probe.get("output") or "").split()
    if lines and lines[0].startswith("/"):
      self.work = lines[0]
    have_py = "HAVE_PY" in lines
    await self.session.write_file(f"{self.work}/pleutil.py",
                                  open(os.path.join(HERE, "pleutil.py"), "rb").read())
    self.hints = deliverable_hints(self.session.instruction, self.session.workdir)
    left = self.session.time_left()
    roots = [self.session.workdir] + sorted({
        m.rstrip("/") for m in re.findall(r"`(/(?:app|filesystem|workspace|data|project|home)[^`\s]*)`",
                                          self.session.instruction)
        if not re.search(r"\.[A-Za-z0-9]{1,5}$", m)})
    roots = [r for i, r in enumerate(roots) if r not in roots[:i]][:6]
    if not have_py:
      out = await self.session.exec(
          "find " + " ".join(shlex.quote(r) for r in roots)
          + " -type f -not -path '*/.git/*' 2>/dev/null | head -400", 60)
      return "Files (python3 is not available in this container):\n" + (out.get("output") or "")
    if left is not None and self.session.limits.get("agent_timeout_sec", 0) < INVENTORY_MIN_TASK_SEC:
      out = await self.session.exec(
          "find " + " ".join(shlex.quote(r) for r in roots)
          + " -maxdepth 3 -type f -not -path '*/.git/*' 2>/dev/null | head -100", 30)
      return "Files:\n" + (out.get("output") or "(none)")
    out = await self.session.exec(
        f"cd {shlex.quote(self.work)} && PLE_WORK={shlex.quote(self.work)} timeout 400"
        f" python3 pleutil.py inventory --budget 330 " + " ".join(shlex.quote(r) for r in roots),
        420)
    index = out.get("output") or ""
    if out.get("timed_out") or not index.strip():
      out = await self.session.exec(
          "find " + " ".join(shlex.quote(r) for r in roots)
          + " -type f -not -path '*/.git/*' 2>/dev/null | head -400", 60)
      index = "(document extraction did not finish)\n" + (out.get("output") or "")
    return core.clip(index, INDEX_CHARS)

  def first_message(self, index: str) -> str:
    parts = [self.session.instruction, "\n\n---\nHarness notes (not part of the task):"]
    if self.hints:
      parts.append("Deliverable paths named in the task (verify against the task text): "
                   + ", ".join(self.hints))
    parts.append(f"Harness work folder (scratch, not graded): {self.work}. "
                 f"Extracted document text: {self.work}/text/. Index:\n{index}")
    return "\n".join(parts)

  # ----------------------------------------------------------------- loop --
  async def run(self) -> str:
    started = time.monotonic()
    real = self.session.deadline
    if self.session.deadline is not None:
      self.session.deadline = min(self.session.deadline, started + BUDGET_SEC)
    try:
      mcp = await self.connect_mcp()
      try:
        index = await self.setup()
      except (taskbridge.TaskError, OSError) as exc:
        index = f"(inventory failed: {exc})"
      return await self.loop(mcp, index)
    finally:
      if real is not None:
        self.session.deadline = min(real, self.session.deadline or real)

  async def loop(self, mcp: str, index: str, opening: str | None = None) -> str:
    left = self.session.time_left()
    self.finish_margin = (core.FINISH_MARGIN_SEC if left is None
                          else min(core.FINISH_MARGIN_SEC, max(left, 0) / 4))
    total = left
    self.messages = [
        {"role": "system", "content": self.system.format(
            workdir=self.session.workdir, mcp=mcp, work=self.work,
            minutes=int(left / 60) if left else "unlimited", steps=self.max_steps)},
        {"role": "user", "content": opening or self.first_message(index)},
    ]
    nudges, head = 0, ""
    while True:
      left = self.session.time_left()
      if left is not None and left < self.finish_margin:
        return await self.finish("Time is almost up.")
      if self.max_steps is not None and self.steps >= self.max_steps:
        return await self.finish("You have used your tool budget.")
      try:
        reply = await self.complete(head=head)
      except core.OutOfTime:
        return await self.finish("Time is almost up, and the model is not answering.")
      except core.CutOff:
        return await self.finish("Time is almost up.")
      arguments = [core.parse_arguments(c) for c in reply.calls.values()]
      if reply.text or reply.calls:
        self.messages.append(reply.message())
      text = core.visible(head + reply.text)
      if text and not self.read_only:
        self.session.final_message = text
      if not reply.calls:
        if core.visible(reply.text) and reply.finish == "length":
          nudges, head = 0, head + reply.text
          self.messages.append({"role": "user", "content": (
              f"Your reply was cut off at the {self.max_output}-token output limit. Continue where it"
              " stopped, and put long content in files rather than in a reply.")})
          continue
        if core.visible(reply.text) or nudges >= 2:
          answer = text or self.session.final_message
          feedback = await self.review(answer, total)
          if not feedback:
            return answer
          nudges, head = 0, ""
          self.messages.append({"role": "user", "content": feedback})
          continue
        nudges += 1
        self.messages.append({"role": "user", "content": (
            "Continue the task; when it is done, answer with your summary of the deliverables.")})
        continue
      nudges, head = 0, ""
      for call, args in zip(reply.calls.values(), arguments):
        self.steps += 1
        result = await self.run_tool(call["name"], args) if isinstance(args, dict) else args
        if reply.finish == "length" and isinstance(args, str):
          result += f" Your reply hit the {self.max_output}-token output limit; write large files in parts."
        self.messages.append({"role": "tool", "tool_call_id": call["id"], "content": result})
      left = self.session.time_left()
      note = ""
      if left is not None:
        note += f"\n[{int(left // 60)} minutes left]"
      note += await self.checkpoint(left, total)
      self.messages[-1]["content"] += note
      if self.prompt_tokens > self.compact_at():
        await self.compact()

  async def checkpoint(self, left: float | None, total: float | None) -> str:
    """Once, past CHECKPOINT_STEP steps or 30% of the time: deliverables yet?"""
    if self.read_only or self.checkpointed or not self.hints:
      return ""
    late = left is not None and total and left < 0.7 * total
    if self.steps < CHECKPOINT_STEP and not late:
      return ""
    self.checkpointed = True
    files = [h for h in self.hints if not h.endswith("/")]
    if not files:
      return ""
    status = await self.check_deliverables(files)
    if "MISSING" in status or "EMPTY" in status or "BROKEN" in status:
      return ("\n[harness checkpoint] Not every deliverable exists yet:\n" + status
              + "\nWrite a first COMPLETE version of each now (all required parts, best current"
              " values), then keep refining in place.")
    return ""

  # --------------------------------------------------------------- review --
  async def review(self, answer: str, total: float | None) -> str:
    """Returns repair instructions for the agent, or "" to finish."""
    if self.read_only or self.reviews >= REVIEW_ROUNDS:
      return ""
    left = self.session.time_left()
    limit = self.session.limits.get("agent_timeout_sec") or 0
    if left is None or limit < REVIEW_MIN_TASK_SEC or left < REVIEW_MIN_LEFT_SEC:
      return ""
    self.reviews += 1
    files = [h for h in self.hints]
    status = await self.check_deliverables(files) if files else "(no deliverable paths detected)"
    ledger = await self.ledger_text(8000)
    brief = (
        "TASK (verbatim):\n" + self.session.instruction
        + "\n\nDELIVERABLE FILE CHECK (harness):\n" + status
        + "\n\nTHE ENGINEER'S PLAN:\n" + (self.plan_text or "(none recorded)")
        + "\n\nEVIDENCE LEDGER:\n" + ledger
        + "\n\nTHE ENGINEER'S FINAL SUMMARY:\n" + answer
        + "\n\nReview the deliverables now.")
    budget = min(1500.0, 0.35 * left)
    reviewer = Agent(self.session, work=self.work, system=REVIEW_SYSTEM,
                     max_steps=REVIEW_MAX_STEPS, read_only=True)
    reviewer.mcp = self.mcp
    if any(t["function"]["name"] == "mcp_call" for t in self.tools):
      reviewer.tools.append(next(t for t in core.MCP_TOOLS if t["function"]["name"] == "mcp_find"))
    mcp_desc = ("\n\nThe task's own tools exist (mcp_find shows them); do not call tools that change"
                " records." if self.mcp else "")
    saved, saved_final = self.session.deadline, self.session.final_message
    self.session.deadline = time.monotonic() + budget
    try:
      verdict = await reviewer.loop(mcp_desc, "", opening=brief)
    except (openai.OpenAIError, taskbridge.TaskError, asyncio.TimeoutError,
            core.OutOfTime) as exc:
      await self.session.log(f"review failed: {exc}"[:500])
      verdict = ""
    finally:
      self.session.deadline = saved
      # the reviewer's text must never become the graded final message
      self.session.final_message = saved_final
    if verdict and verdict == self.session.final_message:
      verdict = ""  # the reviewer produced nothing of its own
    await self.session.log(f"review {self.reviews}: {verdict[:1500]}")
    must_fix = re.search(r"MISSING|EMPTY|BROKEN", status)
    if not must_fix and (not verdict or re.search(r"VERDICT:\s*PASS", verdict, re.I)):
      return ""
    return (
        "[harness] An independent checking engineer reviewed your deliverables."
        + ("\nFile check:\n" + status if must_fix else "")
        + "\nReviewer's findings:\n" + (verdict or "(no review)")
        + "\n\nVerify each finding against the documents (the reviewer can be wrong), fix the real ones in"
        " place, keep every deliverable complete and consistent, re-run check_deliverables, then answer"
        " with your final summary.")

  # ---------------------------------------------------------------- tools --
  async def run_tool(self, name: str, args: dict[str, Any]) -> str:
    if self.read_only and name not in READ_ONLY_TOOLS and name != "mcp_find":
      return "error: the reviewer may not change files or records"
    try:
      if name == "python":
        return core.clip(await self.python(**args))
      if name == "search_docs":
        return core.clip(await self.search_docs(**args))
      if name == "evidence":
        return core.clip(await self.evidence(**args))
      if name == "plan":
        self.plan_text = str(args.get("checklist", ""))[:20000]
        return "plan saved"
      if name == "check_deliverables":
        paths = args.get("paths") or self.hints
        return core.clip(await self.check_deliverables([str(p) for p in paths]))
    except taskbridge.TaskError as exc:
      return f"error: {exc}"
    except (TypeError, ValueError, KeyError) as exc:
      return f"error: {type(exc).__name__}: {exc}"
    return await super().run_tool(name, args)

  def cap(self, want: int) -> int:
    cap = int(self.session.limits.get("exec_timeout_sec") or 600)
    left = self.session.time_left()
    if left is not None:
      cap = min(cap, max(1, int(left - self.finish_margin)))
    return taskbridge.positive_int(want, 300, cap)

  async def python(self, code: str, filename: str = "", timeout_sec: int = 300,
                   **_: Any) -> str:
    self.scripts += 1
    fname = re.sub(r"[^A-Za-z0-9_.-]", "_", str(filename or _.get("name") or ""))[:80] or f"step_{self.scripts:03d}.py"
    if not fname.endswith(".py"):
      fname += ".py"
    path = f"{self.work}/py/{fname}"
    await self.session.write_file(path, code)
    t = self.cap(timeout_sec)
    result = await self.session.exec(
        f"cd {shlex.quote(self.session.workdir)} && PLE_WORK={shlex.quote(self.work)}"
        f" PYTHONPATH={shlex.quote(self.work)}${{PYTHONPATH:+:$PYTHONPATH}} MPLBACKEND=Agg"
        f" python3 {shlex.quote(path)}", t)
    note = " (timed out)" if result.get("timed_out") else ""
    return f"[{path}] exit code {result['exit_code']}{note}\n{result['output'] or '(no output)'}"

  async def search_docs(self, pattern: str, max_hits: int = 60) -> str:
    result = await self.session.exec(
        f"cd {shlex.quote(self.work)} && PLE_WORK={shlex.quote(self.work)} python3 pleutil.py search"
        f" {shlex.quote(pattern)} {int(max_hits or 60)}", 120)
    return result.get("output") or "(no output)"

  async def evidence(self, action: str, entries: list[dict[str, Any]] | None = None) -> str:
    if action == "list":
      return await self.ledger_text(25000)
    lines = []
    for e in entries or []:
      if not isinstance(e, dict):
        continue
      lines.append(json.dumps({k: e.get(k) for k in ("quantity", "value", "unit", "source", "note")},
                              default=str, ensure_ascii=False))
    if not lines:
      return "error: no entries"
    await self.session.write_file(f"{self.work}/ledger.jsonl", "\n".join(lines) + "\n", append=True)
    self.ledger_count += len(lines)
    missing = [json.loads(l)["quantity"] for l in lines if not json.loads(l).get("source")]
    return (f"recorded {len(lines)} entries ({self.ledger_count} this session)"
            + (f"; WARNING no source for: {missing}" if missing else ""))

  async def ledger_text(self, limit: int) -> str:
    try:
      result = await self.session.exec(
          f"cd {shlex.quote(self.work)} && PLE_WORK={shlex.quote(self.work)} python3 pleutil.py ledger", 60)
      return core.clip(result.get("output") or "(empty)", limit)
    except taskbridge.TaskError:
      return "(ledger unavailable)"

  async def check_deliverables(self, paths: list[str]) -> str:
    if not paths:
      return "no paths given"
    result = await self.session.exec(
        f"cd {shlex.quote(self.work)} && PLE_WORK={shlex.quote(self.work)} timeout 170 python3 pleutil.py"
        " check " + " ".join(shlex.quote(p) for p in paths), 180)
    return result.get("output") or "(no output)"

  # --------------------------------------------------------- model calls --
  async def complete(self, tool_choice: str = "auto", reserve: float | None = None,
                     head: str | None = None) -> core.Reply:
    """core.Agent.complete with Retry-After aware waits and quota detection."""
    reserve = self.finish_margin if reserve is None else reserve
    waits = iter(core.RETRY_WAITS)
    while True:
      retry_after = 0.0
      try:
        reply = await self.stream(self.messages, tool_choice, reserve, head)
        if reply.finish is None:
          raise core.StreamCut("the stream ended without a finish reason")
        await self.record(reply)
        return reply
      except openai.APIStatusError as exc:
        if exc.status_code == 400 and await self.remedy(str(exc)):
          continue
        if not (exc.status_code in (408, 409, 429) or exc.status_code >= 500):
          raise
        if exc.status_code == 429 and DAILY_QUOTA.search(str(exc)):
          await self.session.log(f"model quota exhausted: {str(exc)[:300]}")
          raise core.OutOfTime(str(exc)[:300]) from exc
        retry_after = self.retry_after(exc)
        failure: Exception = exc
      except core.StreamBadRequest as exc:
        if await self.remedy(str(exc)):
          continue
        raise
      except (openai.APIError, core.StreamCut) as exc:
        failure = exc
      wait = next(waits, None)
      if wait is None:
        raise failure
      wait = max(wait, min(retry_after, 600))
      left = self.session.time_left()
      if left is not None and left - wait < reserve:
        await self.session.log(f"model call failed ({str(failure)[:300]}); no time left to wait {wait}s")
        raise core.OutOfTime(str(failure)[:300]) from failure
      await self.session.log(f"model call failed ({str(failure)[:300]}); again in {wait:.0f}s")
      await asyncio.sleep(wait)

  @staticmethod
  def retry_after(exc: openai.APIStatusError) -> float:
    try:
      value = exc.response.headers.get("retry-after")
      if value:
        return float(value)
    except (AttributeError, ValueError):
      pass
    m = re.search(r"retry(?:Delay| in)[\"':\s]*([\d.]+)\s*s", str(exc), re.I)
    return float(m.group(1)) if m else 0.0

  async def compact(self, force: bool = False) -> bool:
    """core compaction, then re-attaches the plan and ledger to the notes."""
    changed = await super().compact(force)
    if len(self.messages) > 2 and self.messages[2].get("role") == "user":
      content = self.messages[2].get("content")
      if isinstance(content, str) and content.startswith("Your notes on the work so far") \
          and "[harness-kept state]" not in content:
        ledger = await self.ledger_text(10000)
        self.messages[2]["content"] = (
            content + "\n\n[harness-kept state]\nPLAN:\n" + (self.plan_text or "(none)")
            + "\n\nEVIDENCE LEDGER:\n" + ledger
            + (f"\n\nDeliverable paths: {', '.join(self.hints)}" if self.hints else ""))
    return changed


async def solve(session: taskbridge.Session) -> str:
  print(f"task: workdir {session.workdir}, model {MODEL}, {len(session.mcp_servers)} MCP server(s)",
        file=sys.stderr)
  agent = Agent(session)
  try:
    return await agent.run()
  except taskbridge.Cancelled:
    raise
  except Exception as exc:  # pylint: disable=broad-except
    # Never leave without a final message: graders read it with the files.
    print(f"harness error: {type(exc).__name__}: {exc}", file=sys.stderr)
    status = ""
    try:
      if agent.hints:
        status = await agent.check_deliverables(agent.hints)
    except Exception:  # pylint: disable=broad-except
      pass
    return (session.final_message or "The harness stopped early.") + (
        "\n\nDeliverables on disk:\n" + status if status else "")


if __name__ == "__main__":
  taskbridge.run(solve)
