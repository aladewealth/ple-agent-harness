"""Discipline adapters: a classifier plus checklist layers (no answer generators).

Each adapter is a short checklist added to the agent's and the reviewer's
prompts. Codes, editions and project values must still come from the task's
own documents; the checklists only say what to check.
"""

from __future__ import annotations

import re

KEYWORDS = {
    "structural": r"\b(structur\w*|beam|column|girder|joist|truss|diaphragm|shear wall|deflection|"
                  r"moment|seismic|wind load|load path|connection|footing|rebar|steel deck|ASCE 7|AISC|ACI 318|"
                  r"roof deck|bracing|chord|drag strut)\b",
    "civil": r"\b(civil|grading|drainage|stormwater|culvert|pavement|earthwork|survey|datum|easement|"
             r"utility|sewer|geotech\w*|settlement|bearing capacity|site plan|right[- ]of[- ]way|"
             r"retaining|cut and fill|quantity takeoff|estimate)\b",
    "electrical": r"\b(electric\w*|feeder|switchboard|switchgear|panelboard|breaker|transformer|kVA|"
                  r"ampacity|voltage drop|short[- ]circuit|fault current|arc flash|NEC|conductor|"
                  r"load schedule|energi[sz]\w*|one[- ]line|single[- ]line|generator|UPS)\b",
    "mechanical": r"\b(mechanical|HVAC|chiller|cooling|heating|boiler|duct\w*|airflow|cfm|pump|piping|"
                  r"pressure drop|heat (load|rejection|exchanger)|refrigerant|ASHRAE|clash|MEP|"
                  r"fire[- ](test|protection)|sprinkler|CFD|simulation|equipment equivalen\w*)\b",
}

CHECKLISTS = {
    "structural": [
        "Trace every load from source to foundation; state the load path explicitly.",
        "Load combinations, factors and code edition come from the project design basis; flag a missing design basis.",
        "Member, connection, diaphragm and deflection checks: demand vs capacity with units and the governing clause.",
        "Wind/seismic parameters (exposure, category, importance, coefficients) traced to the supplied documents.",
        "Drawing revisions, sheet index and comment dispositions are consistent with the calculations.",
    ],
    "civil": [
        "Survey datum and coordinate system stated and consistent across drawings and calculations.",
        "Boundaries, easements and setbacks respected; utility conflicts and clearances checked.",
        "Geotechnical values (bearing, settlement, groundwater) traced to the geotechnical report and revision.",
        "Drainage continuity: slopes, inverts, capacities and outfalls checked end to end.",
        "Quantities and cost estimates traceable to takeoffs and unit rates in the documents.",
    ],
    "electrical": [
        "Connected and demand loads reconcile between the load schedule, panel schedules and one-line.",
        "Feeder and conductor ampacity, voltage drop, and protective-device ratings checked with units.",
        "Fault current / interrupting ratings and equipment ratings supported by evidence in the documents.",
        "Drawing, schedule and specification values agree; plan-review comments each get a response.",
        "Energization prerequisites and safety checks are never assumed complete without evidence.",
    ],
    "mechanical": [
        "Energy and mass balances close; heat loads and rejection consistent across calcs and schedules.",
        "Flow, pressure drop and equipment selection within the equipment envelope and stated limits.",
        "Clash and clearance checks use the model geometry; report each clash with location.",
        "Equipment equivalency compares every specified parameter, not only capacity.",
        "Simulation or fire-test validation: convergence, boundary conditions and acceptance criteria stated.",
    ],
}


def classify(text: str) -> list[str]:
  """Returns the disciplines the task touches, strongest first (may be empty)."""
  scores = {d: len(re.findall(rx, text, re.I)) for d, rx in KEYWORDS.items()}
  ranked = sorted((s, d) for d, s in scores.items() if s > 0)
  ranked.reverse()
  if not ranked:
    return []
  top = ranked[0][0]
  return [d for s, d in ranked if s >= max(2, top * 0.4)] or [ranked[0][1]]


def checklist(disciplines: list[str]) -> str:
  """The prompt section for these disciplines ('' when none was detected)."""
  if not disciplines:
    return ""
  parts = ["Discipline checklist (" + ", ".join(disciplines) + "; check what applies to this task):"]
  for d in disciplines:
    parts += [f"- [{d}] {item}" for item in CHECKLISTS[d]]
  return "\n".join(parts)
