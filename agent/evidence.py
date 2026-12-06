"""Host-side side of the evidence ledger (the ledger file lives in the task container)."""

from __future__ import annotations

import json
from typing import Any

import pleutil


def to_jsonl(entries: list[Any] | None) -> tuple[list[str], list[str]]:
  """Normalizes tool entries to the spec schema; returns (json lines, claims lacking a source)."""
  lines, unsourced = [], []
  for e in entries or []:
    if not isinstance(e, dict):
      continue
    rec = pleutil.evidence_record(e)
    lines.append(json.dumps(rec, default=str, ensure_ascii=False))
    if not rec["source"]:
      unsourced.append(str(rec["claim"]))
  return lines, unsourced
