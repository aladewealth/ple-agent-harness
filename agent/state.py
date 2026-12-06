"""Task state machine, phase budget and the per-task run record.

States follow the build specification:
  RECEIVED -> INVENTORIED -> EVIDENCE_READY -> PLANNED -> EXECUTING
           -> VERIFYING -> DELIVERABLES_READY -> FINALIZED
and any state may become BLOCKED (missing input or tool), recorded with what
was missing. Transitions are logged to the evaluator so runs are inspectable.
The run record holds metrics only (no task content), for score-vs-cost and
failure analysis on the public dev set.
"""

from __future__ import annotations

import json
import time
from typing import Any

STATES = ("RECEIVED", "INVENTORIED", "EVIDENCE_READY", "PLANNED", "EXECUTING",
          "VERIFYING", "DELIVERABLES_READY", "FINALIZED", "BLOCKED")
ORDER = {s: i for i, s in enumerate(STATES[:-1])}

# Share of the task budget each phase should end by (brief: 5% inventory, 15%
# planning and evidence, 55% execution, 20% verification and repair, 5% packaging).
PHASE_END = {"INVENTORIED": 0.05, "PLANNED": 0.20, "EXECUTING": 0.75, "VERIFYING": 0.95}


class TaskState:
  """Tracks the state, its history, a phase nudge and the run metrics."""

  def __init__(self, log: Any = None):
    self.state = "RECEIVED"
    self.started = time.monotonic()
    self.history: list[tuple[float, str, str]] = [(0.0, "RECEIVED", "")]
    self.blocked: list[str] = []
    self.log = log  # async callable(text) or None
    self.nudged: set[str] = set()
    self.metrics: dict[str, Any] = {
        "model_calls": 0, "input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0,
        "tool_calls": 0, "tool_errors": 0, "evidence_entries": 0, "reviews": 0,
        "review_verdicts": [], "checks_passed": 0, "checks_failed": 0,
    }

  async def advance(self, new: str, why: str = "") -> None:
    """Moves forward (never backward, except VERIFYING -> EXECUTING for repair)."""
    if new == "BLOCKED":
      self.blocked.append(why[:300])
      await self._log(f"state BLOCKED: {why[:300]}")
      return
    repair = self.state in ("VERIFYING", "DELIVERABLES_READY") and new == "EXECUTING"
    if ORDER.get(new, -1) <= ORDER.get(self.state, -1) and not repair:
      return
    self.state = new
    self.history.append((round(time.monotonic() - self.started, 1), new, why[:200]))
    await self._log(f"state {new}" + (f": {why[:200]}" if why else ""))

  def phase_note(self, elapsed_share: float | None) -> str:
    """A one-time nudge when a phase runs past its share of the budget."""
    if elapsed_share is None:
      return ""
    if self.state in ("RECEIVED", "INVENTORIED", "EVIDENCE_READY") and elapsed_share > PHASE_END["PLANNED"] \
        and "plan" not in self.nudged:
      self.nudged.add("plan")
      return ("\n[harness phase] 20% of the time is gone and there is no plan yet: call `plan` with the"
              " deliverables checklist now and start producing files.")
    if self.state in ("PLANNED", "EXECUTING") and elapsed_share > PHASE_END["EXECUTING"] \
        and "verify" not in self.nudged:
      self.nudged.add("verify")
      return ("\n[harness phase] 75% of the time is gone: finish the deliverables now and move to"
              " verification (check_deliverables, recompute key values, cross-file consistency).")
    if elapsed_share > PHASE_END["VERIFYING"] and "package" not in self.nudged:
      self.nudged.add("package")
      return ("\n[harness phase] 95% of the time is gone: stop refining, make sure every deliverable is"
              " complete on disk, and answer with your final summary.")
    return ""

  def record(self, **extra: Any) -> dict[str, Any]:
    rec = {"elapsed_sec": round(time.monotonic() - self.started, 1), "final_state": self.state,
           "states": [s for _, s, _ in self.history], "blocked": self.blocked}
    rec.update(self.metrics)
    rec.update(extra)
    return rec

  async def emit(self, **extra: Any) -> None:
    await self._log("RUN_RECORD " + json.dumps(self.record(**extra), default=str))

  async def _log(self, text: str) -> None:
    if self.log is not None:
      try:
        await self.log(text)
      except Exception:  # pylint: disable=broad-except
        pass
