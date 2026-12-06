"""Unit tests for pleutil (units, evidence schema, revisions) and the agent package."""
import asyncio, json, os, sys, tempfile
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..")
sys.path.insert(0, ROOT)
os.environ["PLE_WORK"] = tempfile.mkdtemp(prefix="ple_unit_")
import pleutil  # noqa: E402
from agent import disciplines, verification  # noqa: E402
from agent.state import TaskState  # noqa: E402


def test_units():
  v = (pleutil.Q(30, "psf") * pleutil.Q(20, "ft")).to("plf")
  assert abs(float(v.value if hasattr(v, "value") else str(v).split()[0]) - 600) < 1e-6


def test_evidence_schema():
  pleutil.cite("wind pressure", 30, "psf", "docs/spec.pdf", location="p4", revision="C")
  r = pleutil.evidence_record({"quantity": "q", "value": 1, "unit": "m", "source": "", "note": "n"})
  assert r["claim"] == "q" and r["units"] == "m" and r["status"] == "uncertain" and r["notes"] == "n"
  assert "docs/spec.pdf @ p4 rev C" in pleutil.ledger_text()


def test_revision_clues():
  assert pleutil.revision_clues("/x/S-101_Rev2_2026-10-01.pdf")["revision"] == "2"
  assert pleutil.revision_clues("/x/S-101 Rev C.pdf")["revision"] == "C"
  assert pleutil.revision_clues("/x/review.pdf")["revision"] == ""


def test_disciplines():
  assert disciplines.classify("Compute roof diaphragm shear and shear wall loads for wind")[0] == "structural"
  assert "electrical" in disciplines.classify("Size the feeder and check voltage drop on the switchboard")
  assert disciplines.classify("hello world") == []
  assert "[mechanical]" in disciplines.checklist(["mechanical"])


def test_verification():
  hints = verification.deliverable_hints("Save the memo to `/app/out/memo.docx`.", "/app")
  assert hints == ["/app/out/memo.docx"]
  assert verification.failures("ok /a\nMISSING /b\n  BROKEN /c: x") == ["MISSING /b", "BROKEN /c: x"]


def test_state_machine():
  logs = []
  async def log(t):
    logs.append(t)
  async def go():
    st = TaskState(log)
    await st.advance("PLANNED"); await st.advance("INVENTORIED")  # no going back
    await st.advance("VERIFYING"); await st.advance("EXECUTING")  # repair is allowed
    await st.advance("BLOCKED", "no CAD tool")
    assert st.phase_note(0.8).startswith("\n[harness phase] 75%")
    await st.emit(model="m")
    return st
  st = asyncio.run(go())
  assert [s for _, s, _ in st.history] == ["RECEIVED", "PLANNED", "VERIFYING", "EXECUTING"]
  rec = json.loads(logs[-1][len("RUN_RECORD "):])
  assert rec["blocked"] == ["no CAD tool"] and rec["model"] == "m"


if __name__ == "__main__":
  for name, fn in list(globals().items()):
    if name.startswith("test_"):
      fn(); print("ok", name)
