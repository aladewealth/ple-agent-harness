"""Optional Sentry Agent Tracing for the harness (dev runs only).

Off unless SENTRY_DSN is set. When on, each task becomes one
`gen_ai.invoke_agent` transaction; every model call is a `gen_ai.chat` span
(Sentry's OpenAI integration, with token usage) and every tool call is a
`gen_ai.execute_tool` span. Prompts and tool payloads are not sent by default
(SENTRY_INCLUDE_PROMPTS=true turns them on for debugging).
"""

from __future__ import annotations

import contextlib
import functools
import os
import sys

DSN = os.environ.get("SENTRY_DSN", "").strip()
INCLUDE_PROMPTS = os.environ.get("SENTRY_INCLUDE_PROMPTS", "false").lower() == "true"
ENABLED = False
_sdk = None

if DSN:
  try:
    import sentry_sdk
    from sentry_sdk.integrations.openai import OpenAIIntegration

    try:
      openai_integration = OpenAIIntegration(include_prompts=INCLUDE_PROMPTS)
    except TypeError:  # older SDKs take no include_prompts
      openai_integration = OpenAIIntegration()

    sentry_sdk.init(
        dsn=DSN,
        traces_sample_rate=1.0,
        send_default_pii=INCLUDE_PROMPTS,
        environment=os.environ.get("SENTRY_ENVIRONMENT", "ple-dev"),
        integrations=[openai_integration],
    )
    _sdk = sentry_sdk
    ENABLED = True
    print("tracing: Sentry agent tracing on", file=sys.stderr)
  except Exception as exc:  # pylint: disable=broad-except
    print(f"tracing: off ({type(exc).__name__}: {exc})", file=sys.stderr)


@contextlib.contextmanager
def agent_span(agent_name: str, model: str):
  """One transaction per task run."""
  if not ENABLED:
    yield None
    return
  with _sdk.start_transaction(
      op="gen_ai.invoke_agent", name="invoke_agent " + agent_name
  ) as tx:
    tx.set_data("gen_ai.operation.name", "invoke_agent")
    tx.set_data("gen_ai.system", "openai")
    tx.set_data("gen_ai.agent.name", agent_name)
    tx.set_data("gen_ai.request.model", model)
    yield tx


def record_usage(tx, agent) -> None:
  """Totals the harness itself counted, attached to the agent transaction."""
  if tx is None:
    return
  for attr in ("prompt_tokens", "total_input_tokens", "total_output_tokens", "model_calls"):
    value = getattr(agent, attr, None)
    if isinstance(value, (int, float)):
      tx.set_data("harness." + attr, value)


def trace_tool(fn):
  """Wraps an async `run_tool(self, name, args)` in an execute_tool span."""
  if not ENABLED:
    return fn

  @functools.wraps(fn)
  async def wrapper(self, name, args):
    with _sdk.start_span(op="gen_ai.execute_tool", name="execute_tool " + str(name)) as span:
      span.set_data("gen_ai.operation.name", "execute_tool")
      span.set_data("gen_ai.tool.name", str(name))
      span.set_data("gen_ai.tool.type", "function")
      if INCLUDE_PROMPTS:
        span.set_data("gen_ai.tool.input", str(args)[:2000])
      try:
        result = await fn(self, name, args)
      except Exception:
        span.set_status("internal_error")
        raise
      text = str(result)
      if text.startswith("error"):
        span.set_status("internal_error")
        span.set_data("tool.error", text[:300])
      span.set_data("tool.result_chars", len(text))
      if INCLUDE_PROMPTS:
        span.set_data("gen_ai.tool.output", text[:2000])
      return result

  return wrapper


def flush() -> None:
  if ENABLED:
    try:
      _sdk.flush(timeout=10)
    except Exception:  # pylint: disable=broad-except
      pass
