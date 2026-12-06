"""Docker-free smoke test of serve.py: a fake taskbridge.Session that runs
commands locally and a scripted fake model (OpenAI streaming shape)."""
import asyncio, json, os, subprocess, sys, tempfile, time, types
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))
os.environ.setdefault("MODEL_NAME", "mock-model")
try:
  import httpx2 as httpx  # openai 3.x
except ImportError:
  import httpx
import openai  # noqa
import model_client as core, harness as serve, taskbridge  # noqa

WD = tempfile.mkdtemp(prefix="ple_task_")
WORK = tempfile.mkdtemp(prefix="ple_work_")


class FakeSession:
  def __init__(self, instruction, timeout):
    self.instruction = instruction
    self.workdir = WD
    self.limits = {"agent_timeout_sec": timeout, "exec_timeout_sec": 600}
    self.mcp_servers = []
    self.deadline = time.monotonic() + timeout
    self.final_message = ""
    self.logs = []

  def time_left(self):
    return None if self.deadline is None else self.deadline - time.monotonic()

  async def exec(self, command, timeout_sec=120):
    p = subprocess.run(["bash", "-c", command], cwd=self.workdir, capture_output=True,
                       text=True, timeout=timeout_sec)
    return {"exit_code": p.returncode, "output": p.stdout + p.stderr, "timed_out": False}

  async def write_file(self, path, data, append=False):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    data = data.encode() if isinstance(data, str) else data
    with open(path, "ab" if append else "wb") as f:
      f.write(data)
    return os.path.getsize(path)

  async def read_file(self, path):
    return open(path, "rb").read()

  async def log(self, text):
    self.logs.append(text)

  async def usage(self, *a):
    pass


def chunk(text=None, call=None, finish=None, usage=None):
  tc = None
  if call:
    tc = [types.SimpleNamespace(index=call[0], id=f"c{call[0]}", type="function",
                                function=types.SimpleNamespace(name=call[1], arguments=json.dumps(call[2])))]
  delta = types.SimpleNamespace(content=text, tool_calls=tc, role="assistant")
  return types.SimpleNamespace(choices=[types.SimpleNamespace(delta=delta, finish_reason=finish, index=0)],
                               usage=usage)


class Script:
  def __init__(self, turns):
    self.turns = list(turns)
    self.calls = 0
    self.fail_first_429 = True

  async def create(self, **kw):
    self.calls += 1
    if self.fail_first_429:
      self.fail_first_429 = False
      req = httpx.Request("POST", "http://mock/v1/chat/completions")
      resp = httpx.Response(429, request=req, headers={"retry-after": "1"})
      raise openai.RateLimitError("rate limited", response=resp, body=None)
    sysmsg = kw["messages"][0]["content"]
    reviewer = "checking engineer" in sysmsg
    turn = self.turns.pop(0) if not reviewer else ("text", "VERDICT: PASS\nDEFECTS: none")
    if kw.get("tool_choice") == "none":
      turn = ("text", "final summary (finish)")
    async def gen():
      u = types.SimpleNamespace(prompt_tokens=100, completion_tokens=10, prompt_tokens_details=None)
      if turn[0] == "text":
        yield chunk(text=turn[1])
        yield chunk(finish="stop", usage=u)
      else:
        for i, (name, args) in enumerate(turn[1]):
          yield chunk(call=(i, name, args))
        yield chunk(finish="tool_calls", usage=u)
    return gen()


async def run_case(timeout):
  global WD, WORK
  WD = tempfile.mkdtemp(prefix="ple_task_"); WORK = tempfile.mkdtemp(prefix="ple_work_")
  out = os.path.join(WD, "out", "hello.txt")
  instr = f"Write the answer and save it to `{out}`. Compute 30 psf x 20 ft in plf."
  script = Script([
      ("calls", [("plan", {"checklist": "- [ ] out/hello.txt"})]),
      ("calls", [("python", {"filename": "calc.py", "code":
          "from pleutil import Q\nimport os\nv=(Q(30,'psf')*Q(20,'ft')).to('plf')\n"
          f"os.makedirs('{os.path.dirname(out)}',exist_ok=True)\nopen('{out}','w').write(str(v))\nprint(v)"})]),
      ("calls", [("evidence", {"action": "add", "entries": [
          {"quantity": "line load", "value": 600, "unit": "plf", "source": "calc:calc.py"}]})]),
      ("calls", [("check_deliverables", {"paths": [out]}), ("search_docs", {"pattern": "psf"})]),
      ("text", "Done: out/hello.txt holds 600 plf."),
  ])
  core.client = types.SimpleNamespace(chat=types.SimpleNamespace(completions=script))
  core.RETRY_WAITS = (1, 1, 1)
  s = FakeSession(instr, timeout)
  agent = serve.Agent(s, work=f"{WORK}/w")
  final = await agent.run()
  print(f"--- timeout={timeout}s model calls={script.calls} reviews={agent.reviews}")
  print("final:", final)
  print("file:", open(out).read() if os.path.exists(out) else "MISSING")
  print("tool results:")
  for m in agent.messages:
    if m.get("role") == "tool":
      print("  ", m["content"][:300].replace("\n", " | "))
  print("logs:", [l[:160] for l in s.logs])
  assert os.path.exists(out) and "600" in open(out).read(), "deliverable wrong"
  assert final


async def reconcile_case():
  """The model claims done before writing the file: reconciliation sends it back once."""
  wd = tempfile.mkdtemp(prefix="ple_task_")
  out = os.path.join(wd, "report.md")
  script = Script([
      ("text", "All done."),
      ("calls", [("write_file", {"path": out, "content": "# Report\n600 plf"})]),
      ("text", "Done: report.md written."),
  ])
  core.client = types.SimpleNamespace(chat=types.SimpleNamespace(completions=script))
  s = FakeSession(f"Write the report and save it to `{out}`.", 300)
  s.workdir = wd
  final = await serve.solve(s)
  states = [l for l in s.logs if l.startswith("state ")]
  record = [l for l in s.logs if l.startswith("RUN_RECORD ")]
  print("--- reconcile case:", final, states)
  print(record[0][:400])
  assert os.path.exists(out), "reconciliation did not get the file written"
  assert "state FINALIZED" in states and record
  rec = json.loads(record[0][len("RUN_RECORD "):])
  assert rec["final_status"] == "finished" and rec["tool_calls"] == 1 and rec["model_calls"] >= 3


async def fallback_case():
  """The model never answers with text: the harness still sends a non-empty final message."""
  wd = tempfile.mkdtemp(prefix="ple_task_")
  script = Script([("text", ""), ("text", ""), ("text", ""), ("text", "")])
  core.client = types.SimpleNamespace(chat=types.SimpleNamespace(completions=script))
  s = FakeSession(f"Save the memo to `{wd}/memo.md`.", 300)
  s.workdir = wd
  final = await serve.solve(s)
  print("--- fallback case:", final[:200].replace("\n", " | "))
  assert final.startswith("Final summary (assembled by the harness") and "MISSING" in final


async def main():
  await run_case(300)    # smoke-sized: no inventory, no review
  await run_case(7200)   # long task: inventory + reviewer
  await reconcile_case()
  await fallback_case()


asyncio.run(main())
print("MOCK SMOKE OK")
