"""ple-agent-harness controller: an engineering-rigor agent for PLE (serve protocol v1).

serve.py only starts the official protocol server (taskbridge.py) and hands each
task session to solve() here. Built on the official `custom-openai` reference
loop (model_client.py, Apache-2.0, Google LLC), which supplies the model client,
streaming, provider-field round-tripping, context compaction, output-limit
recovery and MCP discovery. This controller adds:

  1. State machine (agent/state.py): RECEIVED -> INVENTORIED -> EVIDENCE_READY ->
     PLANNED -> EXECUTING -> VERIFYING -> DELIVERABLES_READY -> FINALIZED (or
     BLOCKED), logged to the evaluator, with phase-budget nudges (5/15/55/20/5 %)
     and a metrics-only RUN_RECORD at the end of every task.
  2. Workspace intelligence: pleutil.py is copied into the task container and
     builds a manifest (revision/date clues, extraction status, revision sets),
     extracts searchable text, keeps the evidence ledger and writes checks.json.
  3. Discipline adapters (agent/disciplines.py): a classifier and checklists for
     structural, civil, electrical and mechanical work, in both prompts.
  4. Task MCP servers: every server initialized, its catalog listed (direct
     functions when small, mcp_find/mcp_call when large), sessions re-initialized
     on expiry.
  5. Engineering tools (agent/tools.py): python, search_docs, evidence, plan,
     check_deliverables.
  6. Control: a hard time budget under the 6 h limit, an early-deliverable
     checkpoint, Retry-After aware backoff on 408/409/429/5xx (never an unchanged
     400), and a guaranteed final message.
  7. Verification (agent/verification.py): an independent read-only reviewer
     agent with at most REVIEW_ROUNDS repair rounds on long tasks, and a final
     deterministic reconciliation of every deliverable named in the task before
     done (one repair round when something is missing).

Environment (all optional): HARNESS_BUDGET_MIN (default 330), REVIEW_ROUNDS
(default 2), plus model_client.py's MAX_OUTPUT_TOKENS, COMPACT_AT_TOKENS and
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

import model_client as core
import taskbridge
import tracing
from agent import disciplines
from agent import evidence as evidence_mod
from agent import tools as tool_defs
from agent import verification
from agent.state import TaskState

MODEL = core.MODEL
BUDGET_SEC = float(os.environ.get("HARNESS_BUDGET_MIN", "330")) * 60
REVIEW_ROUNDS = int(os.environ.get("REVIEW_ROUNDS", "2"))
# a review only runs on tasks at least this long, with at least this much left
REVIEW_MIN_TASK_SEC = 1800
REVIEW_MIN_LEFT_SEC = 1200
REVIEW_MAX_STEPS = 40
INVENTORY_MIN_TASK_SEC = 900  # skip the document index on smoke-sized tasks
INDEX_CHARS = int(os.environ.get("INDEX_CHARS", "24000"))
CHECKPOINT_STEP = 45  # nudge for a first complete deliverable by this step
# Waits between failed model calls; a Retry-After header can lengthen one.
core.RETRY_WAITS = (5, 15, 30, 60, 90, 120, 180, 240, 300)
DAILY_QUOTA = re.compile(r"per.?day|PerDay|daily", re.I)
HERE = os.path.dirname(os.path.abspath(__file__))


def _prompt(name: str) -> str:
  with open(os.path.join(HERE, "prompts", name), encoding="utf-8") as f:
    return f.read().strip()


SYSTEM = _prompt("system.md")
REVIEW_SYSTEM = _prompt("reviewer.md")
TOOLS_EXTRA = tool_defs.EXTRA
READ_ONLY_TOOLS = tool_defs.READ_ONLY



deliverable_hints = verification.deliverable_hints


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
    self.reconciled = False
    limit = session.limits.get("agent_timeout_sec") or 0
    if 0 < limit < INVENTORY_MIN_TASK_SEC and not os.environ.get("REASONING_EFFORT"):
      self.effort = {"reasoning_effort": "low"}  # a few-minute task: answer fast
    self.state = TaskState(None if read_only else session.log)
    self.disciplines = disciplines.classify(session.instruction)
    self.discipline_text = disciplines.checklist(self.disciplines)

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
      await self.state._log(f"disciplines: {', '.join(self.disciplines) or 'unclassified'}")
      mcp = await self.connect_mcp()
      try:
        index = await self.setup()
        await self.state.advance("INVENTORIED", f"{index.count(chr(10)) + 1} index lines")
      except (taskbridge.TaskError, OSError) as exc:
        index = f"(inventory failed: {exc})"
        await self.state.advance("BLOCKED", f"inventory failed: {exc}")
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
            workdir=self.session.workdir, mcp=mcp, work=self.work, discipline=self.discipline_text,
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
          feedback = await self.review(answer, total) or await self.reconcile()
          if not feedback:
            await self.state.advance("DELIVERABLES_READY")
            return answer
          await self.state.advance("EXECUTING", "repair after verification")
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
        self.state.metrics["tool_calls"] += 1
        result = await self.run_tool(call["name"], args) if isinstance(args, dict) else args
        if isinstance(result, str) and result.startswith("error"):
          self.state.metrics["tool_errors"] += 1
        await self.track(call["name"], args)
        if reply.finish == "length" and isinstance(args, str):
          result += f" Your reply hit the {self.max_output}-token output limit; write large files in parts."
        self.messages.append({"role": "tool", "tool_call_id": call["id"], "content": result})
      left = self.session.time_left()
      note = ""
      if left is not None:
        note += f"\n[{int(left // 60)} minutes left]"
      note += await self.checkpoint(left, total)
      if not self.read_only and left is not None and total:
        note += self.state.phase_note(1 - left / total)
      self.messages[-1]["content"] += note
      if self.prompt_tokens > self.compact_at():
        await self.compact()

  async def fallback_summary(self) -> str:
    """A final message built from the files on disk when the model gave none (graders read it)."""
    parts = ["Final summary (assembled by the harness: the model did not return one, usually because the"
             " model endpoint was unavailable near the end)."]
    try:
      if self.hints:
        parts.append("Deliverables on disk:\n" + await self.check_deliverables(self.hints))
      else:
        out = await self.session.exec(
            f"find {shlex.quote(self.session.workdir)} -maxdepth 4 -type f -newer"
            f" {shlex.quote(self.work)}/pleutil.py -not -path '*/.git/*' 2>/dev/null | head -50", 30)
        files = (out.get("output") or "").strip()
        parts.append("Files written during the task:\n" + (files or "(none found)"))
    except (taskbridge.TaskError, OSError):
      pass
    if self.plan_text:
      parts.append("Plan and status:\n" + core.clip(self.plan_text, 6000))
    if self.ledger_count:
      parts.append("Key inputs and results (evidence ledger):\n" + await self.ledger_text(6000))
    parts.append("All outputs require review by a qualified licensed engineer before any real-world use.")
    return "\n\n".join(parts)

  async def track(self, name: str, args: Any) -> None:
    """State transitions from what the agent just did."""
    if self.read_only:
      return
    if name == "evidence" and isinstance(args, dict) and args.get("action") == "add":
      await self.state.advance("EVIDENCE_READY")
    elif name == "plan":
      await self.state.advance("PLANNED")
    elif name in ("write_file", "edit_file", "python", "bash") and self.state.state in (
        "EVIDENCE_READY", "PLANNED") and (name != "bash" or self.plan_text):
      await self.state.advance("EXECUTING")

  async def reconcile(self) -> str:
    """Deterministic final check of every deliverable named in the task (once)."""
    if self.read_only or self.reconciled:
      return ""
    self.reconciled = True
    await self.state.advance("VERIFYING", "deliverable reconciliation")
    files = [h for h in self.hints]
    if not files:
      return ""
    try:
      status = await self.check_deliverables(files)
    except taskbridge.TaskError:
      return ""
    bad = verification.failures(status)
    self.state.metrics["checks_failed"] += len(bad)
    self.state.metrics["checks_passed"] += max(0, len(status.splitlines()) - len(bad))
    left = self.session.time_left()
    if not bad or (left is not None and left < 3 * self.finish_margin):
      return ""
    return verification.reconcile_message(status)

  async def record(self, reply: core.Reply) -> None:
    await super().record(reply)
    m = self.state.metrics
    m["model_calls"] += 1
    if reply.usage is not None:
      m["input_tokens"] += reply.usage.prompt_tokens or 0
      m["output_tokens"] += reply.usage.completion_tokens or 0
      m["cache_read_tokens"] += getattr(getattr(reply.usage, "prompt_tokens_details", None),
                                        "cached_tokens", 0) or 0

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
    self.state.metrics["reviews"] = self.reviews
    await self.state.advance("VERIFYING", f"review {self.reviews}")
    files = [h for h in self.hints]
    status = await self.check_deliverables(files) if files else "(no deliverable paths detected)"
    ledger = await self.ledger_text(8000)
    brief = verification.review_brief(self.session.instruction, status, self.plan_text, ledger, answer)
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
    if verdict and verdict == saved_final:
      verdict = ""  # the reviewer produced nothing of its own
    for k in ("model_calls", "input_tokens", "output_tokens", "cache_read_tokens"):
      self.state.metrics[k] += reviewer.state.metrics[k]
    self.state.metrics["review_verdicts"].append(
        "pass" if verification.passed(verdict) else "fix" if verdict else "none")
    await self.session.log(f"review {self.reviews}: {verdict[:1500]}")
    must_fix = bool(verification.failures(status))
    if not must_fix and (not verdict or verification.passed(verdict)):
      return ""
    return verification.repair_message(status, verdict, must_fix)

  # ---------------------------------------------------------------- tools --
  @tracing.trace_tool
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
    lines, unsourced = evidence_mod.to_jsonl(entries)
    if not lines:
      return "error: no entries"
    await self.session.write_file(f"{self.work}/evidence.jsonl", "\n".join(lines) + "\n", append=True)
    self.ledger_count += len(lines)
    self.state.metrics["evidence_entries"] = self.ledger_count
    return (f"recorded {len(lines)} entries ({self.ledger_count} this session)"
            + (f"; WARNING no source for: {unsourced}" if unsourced else ""))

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
  status = "finished"
  try:
    with tracing.agent_span("ple-agent-harness", MODEL) as _tx:
      try:
        answer = await agent.run()
      finally:
        tracing.record_usage(_tx, agent)
    if not core.visible(answer or ""):
      status = "finished:fallback_summary"
      answer = await agent.fallback_summary()
    await agent.state.advance("FINALIZED")
    return answer
  except taskbridge.Cancelled:
    status = "cancelled"
    raise
  except Exception as exc:  # pylint: disable=broad-except
    # Never leave without a final message: graders read it with the files.
    status = f"error:{type(exc).__name__}"
    print(f"harness error: {type(exc).__name__}: {exc}", file=sys.stderr)
    files = ""
    try:
      if agent.hints:
        files = await agent.check_deliverables(agent.hints)
    except Exception:  # pylint: disable=broad-except
      pass
    if core.visible(session.final_message or ""):
      return session.final_message + ("\n\nDeliverables on disk:\n" + files if files else "")
    return await agent.fallback_summary()
  finally:
    await agent.state.emit(model=MODEL, disciplines=agent.disciplines, final_status=status,
                           deliverables_named=len(agent.hints))


if __name__ == "__main__":
  try:
    taskbridge.run(solve)
  finally:
    tracing.flush()
