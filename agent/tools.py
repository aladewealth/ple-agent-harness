"""Tool schemas the harness adds to the base loop's bash/read_file/write_file/edit_file."""

from __future__ import annotations

import model_client as core

EVIDENCE_ITEM = {
    "type": "object",
    "properties": {
        "claim": {"type": "string", "description": "requirement or value used"},
        "value": {"type": ["string", "number"]},
        "units": {"type": "string", "description": "as stated in the source"},
        "source": {"type": "string", "description": "path of the source document, or calc:<script>"},
        "location": {"type": "string", "description": "page / sheet!cell / clause / drawing layer"},
        "revision": {"type": "string", "description": "revision/date if known"},
        "status": {"type": "string", "enum": ["verified", "conflicting", "uncertain"]},
        "notes": {"type": "string", "description": "interpretation and provenance"},
    },
    "required": ["claim", "value", "units", "source"],
}

EXTRA = [
    core.tool(
        "python",
        "Run a Python 3 script in the task container (working directory: the"
        " task workdir; `pleutil` with Q/u/cite is importable). The script is"
        " saved under the harness work folder so it can be re-run. Returns"
        " exit code and output.",
        ["code"],
        code={"type": "string", "description": "The full script."},
        filename={"type": "string", "description": "Optional file name, e.g. wind_loads.py, to keep it."},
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
        "Evidence ledger of governing inputs and key results (claim, value, units, source, location,"
        " revision, status), kept outside the conversation, re-attached after compaction and shown to"
        " the reviewer. action=add with entries, or action=list.",
        ["action"],
        action={"type": "string", "enum": ["add", "list"]},
        entries={"type": "array", "items": EVIDENCE_ITEM},
    ),
    core.tool(
        "plan",
        "Set or update the deliverables checklist and work plan (markdown, [ ] / [x] items; per"
        " deliverable: path, format, required parts, evidence needed, tool action, validation rule)."
        " Kept outside the conversation, so it survives context compaction.",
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

READ_ONLY = {"bash", "read_file", "python", "search_docs", "check_deliverables", "evidence", "mcp_find"}
