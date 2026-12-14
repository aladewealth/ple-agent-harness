"""Verification helpers: deliverable reconciliation and the reviewer's brief."""

from __future__ import annotations

import re

FAILED = re.compile(r"^\s*(MISSING|EMPTY|BROKEN)\b", re.M)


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
        if "/" not in p and not re.search(r"output|deliver|file named|files named", sentence, re.I):
          continue
        p = base.rstrip("/") + "/" + p
      if p not in found:
        found.append(p)
  return found[:20]


def failures(status: str) -> list[str]:
  """Lines of a check_deliverables report that are missing, empty or broken."""
  return [l.strip() for l in status.splitlines() if FAILED.match(l)]


def review_brief(instruction: str, status: str, plan: str, ledger: str, answer: str) -> str:
  return ("TASK (verbatim):\n" + instruction
          + "\n\nDELIVERABLE FILE CHECK (harness):\n" + status
          + "\n\nTHE ENGINEER'S PLAN:\n" + (plan or "(none recorded)")
          + "\n\nEVIDENCE LEDGER:\n" + ledger
          + "\n\nTHE ENGINEER'S FINAL SUMMARY:\n" + answer
          + "\n\nReview the deliverables now.")


def passed(verdict: str) -> bool:
  return bool(re.search(r"VERDICT:\s*PASS", verdict or "", re.I))


def repair_message(status: str, verdict: str, must_fix: bool) -> str:
  return ("[harness] An independent checking engineer reviewed your deliverables."
          + ("\nFile check:\n" + status if must_fix else "")
          + "\nReviewer's findings:\n" + (verdict or "(no review)")
          + "\n\nVerify each finding against the documents (the reviewer can be wrong), fix the real ones in"
          " place (smallest corrective change, then re-run only the affected checks), keep every deliverable"
          " complete and consistent, re-run check_deliverables, then answer with your final summary.")


def reconcile_message(status: str) -> str:
  return ("[harness] Final reconciliation before done: not every deliverable named in the task is on disk"
          " and readable:\n" + status + "\nCreate or fix each one now (complete, at the exact path and format),"
          " re-run check_deliverables, then answer with your final summary.")
