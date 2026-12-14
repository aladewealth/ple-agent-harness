"""Engineering helpers the harness copies into the task container.

Pure standard library (the task image may lack numpy/pint), Python 3.8+.
Imported by the model's own scripts (`from pleutil import Q, u, cite`) and run
by the harness as a CLI:

  python3 pleutil.py inventory <root> [<root> ...]   index and extract documents
  python3 pleutil.py search <regex> [max_hits]       grep the extracted text
  python3 pleutil.py check <path> [<path> ...]       validate deliverable files
  python3 pleutil.py ledger                          print the evidence ledger

Outputs in PLE_WORK: manifest.json (one record per file: path, ext, size,
mtime, revision/date clues, extraction status, stale flag), INDEX.md, text/
(extracted text), evidence.jsonl (the evidence ledger, spec schema: claim,
source, location, value, units, revision, status, notes) and checks.json
(machine-readable deliverable checks: name, status, path, detail).

Everything it writes goes under its own folder (PLE_WORK, default the folder
holding this file), never into the task's deliverable paths.
"""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
import sys
import zipfile

WORK = os.environ.get("PLE_WORK") or os.path.dirname(os.path.abspath(__file__))
TEXT = os.path.join(WORK, "text")
LEDGER = os.path.join(WORK, "evidence.jsonl")
MANIFEST = os.path.join(WORK, "manifest.json")
CHECKS = os.path.join(WORK, "checks.json")
EVIDENCE_FIELDS = ("claim", "source", "location", "value", "units", "revision", "status", "notes")
EVIDENCE_STATUS = ("verified", "conflicting", "uncertain")

# ---------------------------------------------------------------- units ----
# Dimensions: (length m, mass kg, time s, current A, temperature K, money USD)
_D = lambda L=0, M=0, T=0, I=0, K=0, C=0: (L, M, T, I, K, C)
_NONE = _D()
_UNITS: dict[str, tuple[float, tuple]] = {}


def _def(names, factor, dims):
  for n in names.split():
    _UNITS[n] = (factor, dims)


G0 = 9.80665
LBM = 0.45359237
LBF = LBM * G0
FT = 0.3048
IN = 0.0254
_def("1 - ul unitless", 1.0, _NONE)
_def("% pct percent", 0.01, _NONE)
_def("rad", 1.0, _NONE)
_def("deg", math.pi / 180, _NONE)
_def("m", 1.0, _D(L=1))
_def("mm", 1e-3, _D(L=1))
_def("cm", 1e-2, _D(L=1))
_def("km", 1e3, _D(L=1))
_def("ft foot feet", FT, _D(L=1))
_def("in inch inches", IN, _D(L=1))
_def("yd", 0.9144, _D(L=1))
_def("mi mile", 1609.344, _D(L=1))
_def("sf sqft", FT**2, _D(L=2))
_def("sy", 0.9144**2, _D(L=2))
_def("acre ac", 4046.8564224, _D(L=2))
_def("ha", 1e4, _D(L=2))
_def("cf cuft", FT**3, _D(L=3))
_def("cy", 0.9144**3, _D(L=3))
_def("L l liter litre", 1e-3, _D(L=3))
_def("gal", 3.785411784e-3, _D(L=3))
_def("kg", 1.0, _D(M=1))
_def("g", 1e-3, _D(M=1))
_def("t tonne", 1e3, _D(M=1))
_def("lbm", LBM, _D(M=1))
_def("s sec", 1.0, _D(T=1))
_def("min", 60.0, _D(T=1))
_def("h hr hour", 3600.0, _D(T=1))
_def("day d", 86400.0, _D(T=1))
_def("yr year", 365.25 * 86400.0, _D(T=1))
_def("Hz", 1.0, _D(T=-1))
_def("N", 1.0, _D(L=1, M=1, T=-2))
_def("kN", 1e3, _D(L=1, M=1, T=-2))
_def("MN", 1e6, _D(L=1, M=1, T=-2))
_def("lbf lb lbs", LBF, _D(L=1, M=1, T=-2))
_def("kip kips k", 1e3 * LBF, _D(L=1, M=1, T=-2))
_def("Pa", 1.0, _D(L=-1, M=1, T=-2))
_def("kPa", 1e3, _D(L=-1, M=1, T=-2))
_def("MPa", 1e6, _D(L=-1, M=1, T=-2))
_def("GPa", 1e9, _D(L=-1, M=1, T=-2))
_def("bar", 1e5, _D(L=-1, M=1, T=-2))
_def("psi", LBF / IN**2, _D(L=-1, M=1, T=-2))
_def("ksi", 1e3 * LBF / IN**2, _D(L=-1, M=1, T=-2))
_def("psf", LBF / FT**2, _D(L=-1, M=1, T=-2))
_def("ksf", 1e3 * LBF / FT**2, _D(L=-1, M=1, T=-2))
_def("inH2O inwc", 249.08891, _D(L=-1, M=1, T=-2))
_def("ftH2O fthd", 2989.0669, _D(L=-1, M=1, T=-2))
_def("plf", LBF / FT, _D(M=1, T=-2))
_def("klf", 1e3 * LBF / FT, _D(M=1, T=-2))
_def("pcf", LBM / FT**3, _D(L=-3, M=1))
_def("J", 1.0, _D(L=2, M=1, T=-2))
_def("kJ", 1e3, _D(L=2, M=1, T=-2))
_def("MJ", 1e6, _D(L=2, M=1, T=-2))
_def("Wh", 3600.0, _D(L=2, M=1, T=-2))
_def("kWh", 3.6e6, _D(L=2, M=1, T=-2))
_def("MWh", 3.6e9, _D(L=2, M=1, T=-2))
_def("BTU Btu btu", 1055.05585262, _D(L=2, M=1, T=-2))
_def("MMBTU MMBtu", 1055.05585262e6, _D(L=2, M=1, T=-2))
_def("therm", 105.505585262e6, _D(L=2, M=1, T=-2))
_def("W VA var", 1.0, _D(L=2, M=1, T=-3))
_def("kW kVA kvar", 1e3, _D(L=2, M=1, T=-3))
_def("MW MVA Mvar", 1e6, _D(L=2, M=1, T=-3))
_def("hp", 745.69987158, _D(L=2, M=1, T=-3))
_def("BTUh Btuh MBH", 1055.05585262 / 3600.0, _D(L=2, M=1, T=-3))
_UNITS["MBH"] = (1e3 * 1055.05585262 / 3600.0, _D(L=2, M=1, T=-3))
_def("TR tonR ton_refrigeration", 12000 * 1055.05585262 / 3600.0, _D(L=2, M=1, T=-3))
_def("A amp", 1.0, _D(I=1))
_def("kA", 1e3, _D(I=1))
_def("mA", 1e-3, _D(I=1))
_def("V", 1.0, _D(L=2, M=1, T=-3, I=-1))
_def("kV", 1e3, _D(L=2, M=1, T=-3, I=-1))
_def("ohm", 1.0, _D(L=2, M=1, T=-3, I=-2))
_def("mohm", 1e-3, _D(L=2, M=1, T=-3, I=-2))
_def("K delta_C dC", 1.0, _D(K=1))
_def("delta_F dF Rdeg", 5.0 / 9.0, _D(K=1))
_def("gpm", 3.785411784e-3 / 60, _D(L=3, T=-1))
_def("cfm", FT**3 / 60, _D(L=3, T=-1))
_def("cfs", FT**3, _D(L=3, T=-1))
_def("mgd MGD", 1e6 * 3.785411784e-3 / 86400, _D(L=3, T=-1))
_def("lps", 1e-3, _D(L=3, T=-1))
_def("mph", 1609.344 / 3600, _D(L=1, T=-1))
_def("fpm", FT / 60, _D(L=1, T=-1))
_def("fps", FT, _D(L=1, T=-1))
_def("kmh kph", 1000 / 3600, _D(L=1, T=-1))
_def("USD usd $", 1.0, _D(C=1))
_def("kUSD", 1e3, _D(C=1))
_def("cmil", (IN / 1000) ** 2 * math.pi / 4, _D(L=2))
_def("kcmil MCM", 1e3 * (IN / 1000) ** 2 * math.pi / 4, _D(L=2))


def _parse(unit: str) -> tuple[float, tuple]:
  """Parses 'kip*ft/in^2', 'lbf/ft2', 'kN m', '1/s' into (factor, dims)."""
  s = unit.strip().replace("**", "^").replace("·", "*").replace(" ", "*")
  s = s.replace("²", "^2").replace("³", "^3")
  factor, dims, sign = 1.0, [0] * 6, 1
  for tok in re.findall(r"[*/]|[^*/]+", s):
    if tok == "*":
      sign = 1
      continue
    if tok == "/":
      sign = -1
      continue
    m = re.fullmatch(r"([A-Za-z_$%][A-Za-z_0-9$%]*?)(?:\^?(-?\d+(?:\.\d+)?))?", tok)
    if not m:
      try:
        factor *= float(tok) ** sign
        continue
      except ValueError:
        raise ValueError(f"cannot read unit {tok!r} in {unit!r}") from None
    name, power = m.group(1), float(m.group(2) or 1)
    if name not in _UNITS:
      raise ValueError(f"unknown unit {name!r} in {unit!r}; known: "
                       + " ".join(sorted(_UNITS)))
    f, d = _UNITS[name]
    p = power * sign
    factor *= f ** p
    dims = [a + b * p for a, b in zip(dims, d)]
  return factor, tuple(dims)


_DIM_NAMES = ("m", "kg", "s", "A", "K", "USD")


def _dim_str(d) -> str:
  out = [f"{n}^{p:g}" if p != 1 else n for n, p in zip(_DIM_NAMES, d) if p]
  return "*".join(out) or "dimensionless"


class Q:
  """A quantity with units and dimension checking.

  Q(30, 'psf') * Q(20, 'ft') -> 600 plf;  (Q(5,'kip')/Q(2,'ft')).to('plf')
  Adding or comparing incompatible dimensions raises ValueError.
  """

  __slots__ = ("si", "dims", "unit")

  def __init__(self, value: float, unit: str = "1", _si=None, _dims=None):
    if _dims is not None:
      self.si, self.dims, self.unit = float(_si), tuple(_dims), unit
      return
    f, d = _parse(unit)
    self.si, self.dims, self.unit = float(value) * f, d, unit

  def to(self, unit: str) -> float:
    f, d = _parse(unit)
    if not _same(d, self.dims):
      raise ValueError(f"cannot convert {_dim_str(self.dims)} to {unit}"
                       f" ({_dim_str(d)})")
    return self.si / f

  def as_(self, unit: str) -> "Q":
    return Q(self.to(unit), unit)

  def check(self, unit: str) -> "Q":
    """Asserts this quantity has the dimensions of `unit`; returns self."""
    self.to(unit)
    return self

  def _other(self, o):
    return o if isinstance(o, Q) else Q(0, "1", _si=float(o), _dims=_NONE)

  def __add__(self, o):
    o = self._other(o)
    if not _same(self.dims, o.dims):
      raise ValueError(f"adding {_dim_str(self.dims)} to {_dim_str(o.dims)}")
    return Q(0, self.unit, _si=self.si + o.si, _dims=self.dims)

  __radd__ = __add__

  def __sub__(self, o):
    return self + (-self._other(o))

  def __rsub__(self, o):
    return self._other(o) - self

  def __neg__(self):
    return Q(0, self.unit, _si=-self.si, _dims=self.dims)

  def __abs__(self):
    return Q(0, self.unit, _si=abs(self.si), _dims=self.dims)

  def __mul__(self, o):
    o = self._other(o)
    return Q(0, f"({self.unit})*({o.unit})", _si=self.si * o.si,
             _dims=[a + b for a, b in zip(self.dims, o.dims)])

  __rmul__ = __mul__

  def __truediv__(self, o):
    o = self._other(o)
    return Q(0, f"({self.unit})/({o.unit})", _si=self.si / o.si,
             _dims=[a - b for a, b in zip(self.dims, o.dims)])

  def __rtruediv__(self, o):
    return self._other(o) / self

  def __pow__(self, p):
    return Q(0, f"({self.unit})^{p}", _si=self.si**p,
             _dims=[a * p for a in self.dims])

  def sqrt(self):
    return self**0.5

  def _cmp(self, o):
    o = self._other(o)
    if not _same(self.dims, o.dims):
      raise ValueError(f"comparing {_dim_str(self.dims)} with {_dim_str(o.dims)}")
    return o.si

  def __lt__(self, o):
    return self.si < self._cmp(o)

  def __le__(self, o):
    return self.si <= self._cmp(o)

  def __gt__(self, o):
    return self.si > self._cmp(o)

  def __ge__(self, o):
    return self.si >= self._cmp(o)

  def __float__(self):
    if any(self.dims):
      raise ValueError(f"{_dim_str(self.dims)} is not dimensionless; use .to()")
    return self.si

  def __repr__(self):
    unit = self.unit if re.fullmatch(r"[A-Za-z_$%0-9^]+", self.unit) else None
    if unit:
      return f"{self.to(unit):.6g} {unit}"
    return f"{self.si:.6g} {_dim_str(self.dims)} (SI)"


def _same(a, b) -> bool:
  return all(abs(x - y) < 1e-9 for x, y in zip(a, b))


def u(text: str) -> Q:
  """Q from a string such as '25 psf' or '1.2e3 kip*ft'."""
  m = re.match(r"\s*([-+]?[\d.]+(?:[eE][-+]?\d+)?)\s*(.*)", text)
  if not m:
    raise ValueError(f"cannot read quantity {text!r}")
  return Q(float(m.group(1)), m.group(2) or "1")


# --------------------------------------------------------------- ledger ----
def evidence_record(entry: dict) -> dict:
  """Normalizes one evidence entry to the spec schema (older keys accepted)."""
  e = dict(entry)
  alias = {"quantity": "claim", "unit": "units", "note": "notes", "source_path": "source",
           "page_or_range": "location", "page": "location"}
  for old, new in alias.items():
    if old in e and not e.get(new):
      e[new] = e.pop(old)
  rec = {k: e.get(k, "") for k in EVIDENCE_FIELDS}
  rec["status"] = rec["status"] if rec["status"] in EVIDENCE_STATUS else "verified" if rec["source"] else "uncertain"
  for k in ("confidence", "used_in"):
    if e.get(k) not in (None, ""):
      rec[k] = e[k]
  return rec


def cite(claim: str, value, units: str, source: str, location: str = "", revision: str = "",
         status: str = "verified", notes: str = "", **extra) -> None:
  """Records one input or result in the evidence ledger (evidence.jsonl).

  source: the document path (or 'calc:<script>'); location: page / sheet!cell /
  clause / layer; status: verified | conflicting | uncertain.
  """
  os.makedirs(WORK, exist_ok=True)
  rec = evidence_record(dict(extra, claim=claim, value=value, units=units, source=source,
                             location=location, revision=revision, status=status, notes=notes))
  with open(LEDGER, "a", encoding="utf-8") as f:
    f.write(json.dumps(rec, default=str) + "\n")


def ledger_text(limit: int = 20000) -> str:
  if not os.path.exists(LEDGER):
    return "(the ledger is empty)"
  rows = []
  for line in open(LEDGER, encoding="utf-8", errors="replace"):
    try:
      r = evidence_record(json.loads(line))
    except ValueError:
      continue
    where = r["source"] + (f" @ {r['location']}" if r["location"] else "") + (
        f" rev {r['revision']}" if r["revision"] else "")
    rows.append(f"- {r['claim']}: {r['value']} {r['units']}  [{where}]"
                + (f" ({r['status']})" if r["status"] != "verified" else "")
                + (f" {r['notes']}" if r["notes"] else ""))
  text = "\n".join(rows)
  return text if len(text) <= limit else text[-limit:]


# ------------------------------------------------------------ inventory ----
SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", "proc", "sys"}
STALE = re.compile(r"supersed|archive|obsolete|\bold\b|void|draft|_rev0|rev[ _-]?a\b", re.I)
REV = re.compile(r"(?:^|(?<=[^A-Za-z]))rev(?:ision)?[ _.-]?([A-Z]?\d{1,2}[A-Z]?|[A-Z])(?![A-Za-z0-9])", re.I)
DATE = re.compile(r"(20\d\d)[-_.]?([01]\d)[-_.]?([0-3]\d)")


def revision_clues(path: str) -> dict:
  """Revision/date clues from a file name (clues only, never source of truth)."""
  name = os.path.basename(path)
  m, d = REV.search(name), DATE.search(name)
  stem = os.path.splitext(name)[0]
  stem = DATE.sub("", REV.sub("", stem))
  stem = re.sub(r"[\s_.-]+", " ", stem).strip().lower()
  return {"revision": m.group(1).upper() if m else "", "date": "-".join(d.groups()) if d else "",
          "stem": stem}


TEXT_EXT = {".txt", ".md", ".csv", ".json", ".yaml", ".yml", ".xml", ".py",
            ".html", ".htm", ".tsv", ".ini", ".cfg", ".toml", ".log", ".sql"}


def _safe_name(path: str) -> str:
  return re.sub(r"[^A-Za-z0-9._-]+", "_", path.strip("/"))[-180:] + ".txt"


def _pdf_text(path: str) -> str:
  try:
    out = subprocess.run(["pdftotext", "-layout", path, "-"], capture_output=True,
                         timeout=60)
    if out.returncode == 0 and out.stdout.strip():
      pages = out.stdout.decode("utf-8", "replace").split("\f")
      return "".join(f"\n=== page {i + 1} ===\n{p}" for i, p in enumerate(pages) if p.strip())
  except (OSError, subprocess.SubprocessError):
    pass
  for mod in ("fitz", "pdfplumber", "pypdf"):
    try:
      if mod == "fitz":
        import fitz  # type: ignore
        doc = fitz.open(path)
        return "".join(f"\n=== page {i + 1} ===\n{p.get_text()}" for i, p in enumerate(doc))
      if mod == "pdfplumber":
        import pdfplumber  # type: ignore
        with pdfplumber.open(path) as pdf:
          return "".join(f"\n=== page {i + 1} ===\n{p.extract_text() or ''}"
                         for i, p in enumerate(pdf.pages))
      import pypdf  # type: ignore
      r = pypdf.PdfReader(path)
      return "".join(f"\n=== page {i + 1} ===\n{p.extract_text() or ''}"
                     for i, p in enumerate(r.pages))
    except Exception:  # pylint: disable=broad-except
      continue
  return ""


def _xml_text(data: bytes) -> str:
  s = data.decode("utf-8", "replace")
  s = re.sub(r"</w:p>|</a:p>|<w:br/>|</w:tr>", "\n", s)
  s = re.sub(r"</w:tc>", " | ", s)
  s = re.sub(r"<[^>]+>", "", s)
  return re.sub(r"[ \t]+", " ", s)


def _office_text(path: str, ext: str) -> str:
  try:
    z = zipfile.ZipFile(path)
  except (zipfile.BadZipFile, OSError):
    return ""
  names = z.namelist()
  if ext == ".docx":
    parts = [n for n in names if re.match(r"word/(document|header\d*|footer\d*|footnotes)\.xml", n)]
    return "\n".join(_xml_text(z.read(n)) for n in parts)
  if ext == ".pptx":
    slides = sorted((n for n in names if re.match(r"ppt/slides/slide\d+\.xml", n)),
                    key=lambda n: int(re.findall(r"\d+", n)[-1]))
    return "".join(f"\n=== slide {i + 1} ===\n{_xml_text(z.read(n))}" for i, n in enumerate(slides))
  return ""


def _xlsx_text(path: str, max_rows: int = 400) -> str:
  try:
    import openpyxl  # type: ignore
  except ImportError:
    return "(openpyxl missing; sheet names: " + ", ".join(
        n for n in zipfile.ZipFile(path).namelist() if n.startswith("xl/worksheets/")) + ")"
  out = []
  try:
    wb = openpyxl.load_workbook(path, data_only=True, read_only=True)
    for ws in wb.worksheets:
      out.append(f"\n=== sheet {ws.title} ===")
      for i, row in enumerate(ws.iter_rows(values_only=True)):
        if i >= max_rows:
          out.append(f"[... more rows; open with openpyxl]")
          break
        if any(c is not None for c in row):
          out.append(" | ".join("" if c is None else str(c) for c in row))
  except Exception as exc:  # pylint: disable=broad-except
    out.append(f"(could not read: {exc})")
  return "\n".join(out)


def _dxf_text(path: str) -> str:
  try:
    import ezdxf  # type: ignore
    doc = ezdxf.readfile(path)
    msp = doc.modelspace()
    counts: dict[str, int] = {}
    texts = []
    for e in msp:
      key = f"{e.dxftype()}@{e.dxf.get('layer', '0')}"
      counts[key] = counts.get(key, 0) + 1
      if e.dxftype() in ("TEXT", "MTEXT"):
        t = e.dxf.text if e.dxftype() == "TEXT" else e.text
        try:
          p = e.dxf.insert
          texts.append(f"[{e.dxf.layer}] ({p[0]:.2f},{p[1]:.2f}) {t}")
        except Exception:  # pylint: disable=broad-except
          texts.append(f"[{e.dxf.layer}] {t}")
    layers = [l.dxf.name for l in doc.layers]
    return ("layers: " + ", ".join(layers) + "\nentities: "
            + ", ".join(f"{k} x{v}" for k, v in sorted(counts.items()))
            + "\ntexts:\n" + "\n".join(texts[:3000]))
  except Exception:  # pylint: disable=broad-except
    data = open(path, "rb").read().decode("utf-8", "replace")
    return "\n".join(re.findall(r"\n\s*1\n([^\n]{2,200})", data)[:3000])


def extract(path: str) -> str:
  ext = os.path.splitext(path)[1].lower()
  try:
    if ext == ".pdf":
      return _pdf_text(path)
    if ext in (".docx", ".pptx"):
      return _office_text(path, ext)
    if ext in (".xlsx", ".xlsm"):
      return _xlsx_text(path)
    if ext == ".dxf":
      return _dxf_text(path)
    if ext == ".ifc":
      data = open(path, "rb").read(3_000_000).decode("utf-8", "replace")
      kinds: dict[str, int] = {}
      for k in re.findall(r"=\s*(IFC[A-Z0-9]+)\(", data):
        kinds[k] = kinds.get(k, 0) + 1
      return ("IFC entity counts (first 3 MB): " + ", ".join(
          f"{k} x{v}" for k, v in sorted(kinds.items(), key=lambda kv: -kv[1])[:60])
          + "\n" + data[:20000])
    if ext in TEXT_EXT or os.path.getsize(path) < 200_000:
      data = open(path, "rb").read(2_000_000)
      if b"\0" in data[:4096]:
        return ""
      return data.decode("utf-8", "replace")
  except Exception as exc:  # pylint: disable=broad-except
    return f"(extraction failed: {exc})"
  return ""


def inventory(roots: list[str], max_files: int = 4000, budget: float = 1e9) -> str:
  import time
  stop = time.monotonic() + budget
  os.makedirs(TEXT, exist_ok=True)
  rows, seen, n, manifest = [], set(), 0, []
  for root in roots:
    if not os.path.exists(root):
      continue
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
      dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
      for fn in sorted(filenames):
        path = os.path.join(dirpath, fn)
        real = os.path.realpath(path)
        if real in seen or not os.path.isfile(path):
          continue
        seen.add(real)
        n += 1
        if n > max_files:
          continue
        size = os.path.getsize(path)
        status = "skipped"
        text = ""
        if size < 80_000_000 and time.monotonic() < stop:
          text = extract(path)
          status = ("failed" if text.startswith("(extraction failed") else
                    "extracted" if text.strip() else "no-text")
        words = len(text.split())
        note = ""
        if text and status == "extracted":
          out = os.path.join(TEXT, _safe_name(path))
          with open(out, "w", encoding="utf-8") as f:
            f.write(f"# source: {path}\n{text}")
          head = re.sub(r"\s+", " ", text.strip())[:110]
          note = f"{words} words; starts: {head}"
        clues = revision_clues(path)
        stale = bool(STALE.search(path))
        manifest.append({"path": path, "ext": os.path.splitext(fn)[1].lower(), "size": size,
                         "mtime": int(os.path.getmtime(path)), "revision": clues["revision"],
                         "date": clues["date"], "stem": clues["stem"], "extraction": status,
                         "stale_name": stale})
        flag = " [LIKELY SUPERSEDED/ARCHIVE: check before use]" if stale else ""
        rev = "".join(f" [{k} {clues[k]}]" for k in ("revision", "date") if clues[k])
        unread = " [UNREADABLE: unresolved evidence]" if status == "failed" else ""
        rows.append(f"{path} ({_size(size)}){rev}{flag}{unread}" + (f"\n    {note}" if note else ""))
  # same document in several revisions/dates: list them so the agent picks the governing one
  groups: dict[str, list[dict]] = {}
  for m in manifest:
    if m["stem"]:
      groups.setdefault(m["stem"] + m["ext"], []).append(m)
  multi = [g for g in groups.values() if len(g) > 1 and any(x["revision"] or x["date"] for x in g)]
  extra = f"\n[... {n - max_files} more files not indexed]" if n > max_files else ""
  if multi:
    extra += "\n\nPossible revision sets (file-name clues only; confirm issue status in transmittals/emails):"
    for g in multi[:40]:
      extra += "\n- " + "; ".join(f"{x['path']} (rev {x['revision'] or '?'}, {x['date'] or 'no date'})" for x in g)
  index = "\n".join(rows) + extra
  with open(os.path.join(WORK, "INDEX.md"), "w", encoding="utf-8") as f:
    f.write(index)
  with open(MANIFEST, "w", encoding="utf-8") as f:
    json.dump(manifest, f, indent=1)
  return index


def _size(n: int) -> str:
  for unit in ("B", "KB", "MB", "GB"):
    if n < 1024:
      return f"{n:.0f} {unit}"
    n /= 1024
  return f"{n:.1f} TB"


def search(pattern: str, max_hits: int = 60) -> str:
  rx = re.compile(pattern, re.I)
  hits = []
  if not os.path.isdir(TEXT):
    return "no extracted text yet (run inventory)"
  for fn in sorted(os.listdir(TEXT)):
    page = ""
    lines = open(os.path.join(TEXT, fn), encoding="utf-8", errors="replace").read().splitlines()
    src = lines[0][10:] if lines and lines[0].startswith("# source: ") else fn
    for i, line in enumerate(lines):
      if line.startswith("=== "):
        page = line.strip("= ").strip()
      if rx.search(line):
        ctx = " ".join(l.strip() for l in lines[max(0, i - 1):i + 2])
        hits.append(f"{src}{' ' + page if page else ''} line {i}: {ctx[:400]}")
        if len(hits) >= max_hits:
          return "\n".join(hits) + "\n[... more hits; narrow the pattern]"
  return "\n".join(hits) or f"no match for {pattern!r}"


# --------------------------------------------------------------- checks ----
def check(paths: list[str]) -> str:
  """Validates deliverables: exists, non-empty, and opens as its format.

  Also writes checks.json (name, status, path, detail) for the run record.
  """
  out = []
  for p in paths:
    if p.endswith("/"):
      if not os.path.isdir(p):
        out.append(f"MISSING folder {p}")
        continue
      files = [os.path.join(d, f) for d, _, fs in os.walk(p) for f in fs]
      out.append(f"folder {p}: {len(files)} files")
      for f in sorted(files)[:40]:
        out.append("  " + _check_file(f))
      continue
    out.append(_check_file(p))
  records = []
  for line in out:
    word, _, rest = line.strip().partition(" ")
    status = {"ok": "pass", "folder": "pass"}.get(word, "fail")
    path = rest.split(" (")[0].split(":")[0] if word != "folder" else rest.split(":")[0]
    records.append({"name": "deliverable_format", "status": status, "path": path, "detail": line.strip()})
  try:
    os.makedirs(WORK, exist_ok=True)
    with open(CHECKS, "w", encoding="utf-8") as f:
      json.dump(records, f, indent=1)
  except OSError:
    pass
  return "\n".join(out)


def _check_file(p: str) -> str:
  if not os.path.exists(p):
    return f"MISSING {p}"
  size = os.path.getsize(p)
  if size == 0:
    return f"EMPTY {p}"
  ext = os.path.splitext(p)[1].lower()
  try:
    if ext in (".zip", ".docx", ".xlsx", ".pptx", ".xlsm"):
      z = zipfile.ZipFile(p)
      bad = z.testzip()
      if bad:
        return f"BROKEN {p}: corrupt member {bad}"
      detail = ""
      if ext == ".zip":
        detail = "; members: " + ", ".join(f"{i.filename} ({i.file_size} B)" for i in z.infolist()[:40])
      if ext in (".xlsx", ".xlsm"):
        try:
          import openpyxl  # type: ignore
          wb = openpyxl.load_workbook(p, read_only=True)
          detail = "; sheets: " + ", ".join(
              f"{ws.title} ({ws.max_row} rows: {', '.join(str(c.value) for c in next(ws.iter_rows(max_row=1)) if c.value is not None)[:160]})"
              for ws in wb.worksheets)
        except Exception as exc:  # pylint: disable=broad-except
          detail = f"; openpyxl could not open it: {exc}"
      return f"ok {p} ({_size(size)}){detail}"
    if ext == ".pdf":
      head = open(p, "rb").read(5)
      if head != b"%PDF-":
        return f"BROKEN {p}: not a PDF header"
      text = _pdf_text(p)
      pages = text.count("=== page ")
      return f"ok {p} ({_size(size)}, {pages} pages with text)"
    if ext == ".json":
      json.load(open(p, encoding="utf-8"))
    if ext == ".dxf":
      try:
        import ezdxf  # type: ignore
        doc = ezdxf.readfile(p)
        return f"ok {p} ({_size(size)}; layers: {', '.join(l.dxf.name for l in doc.layers)}; {len(doc.modelspace())} entities)"
      except ImportError:
        pass
    if ext == ".py":
      compile(open(p, encoding="utf-8").read(), p, "exec")
  except Exception as exc:  # pylint: disable=broad-except
    return f"BROKEN {p}: {type(exc).__name__}: {exc}"
  return f"ok {p} ({_size(size)})"


def main(argv: list[str]) -> int:
  if len(argv) < 2:
    print(__doc__)
    return 2
  cmd, args = argv[1], argv[2:]
  if cmd == "inventory":
    budget = 1e9
    if args[:1] == ["--budget"]:
      budget, args = float(args[1]), args[2:]
    print(inventory(args, budget=budget))
  elif cmd == "search":
    print(search(args[0], int(args[1]) if len(args) > 1 else 60))
  elif cmd == "check":
    print(check(args))
  elif cmd == "ledger":
    print(ledger_text())
  else:
    print(__doc__)
    return 2
  return 0


if __name__ == "__main__":
  sys.exit(main(sys.argv))
