"""Сборка агентов на модели из .env + учёт LLM-вызовов.

Каждый запуск агента пишется в llm_calls: trace_id хода, имя агента,
модель, токены (из result.context_wrapper.usage), латентность вокруг
запуска. По этой таблице считается стоимость сценария.

TODO(failover): если llm_pool.enabled() — запуск через
  llm_pool.run_with_failover, в llm_calls — фактический провайдер.
"""
from __future__ import annotations

import time

from agents import Agent, AgentOutputSchema, Runner

from core import config, db


def build_agent(name: str, instructions: str, tools=None, output_type=None) -> Agent:
    kwargs: dict = {
        "name": name,
        "instructions": instructions,
        "model": config.MODEL_NAME or config.setup_model(),
        "tools": list(tools or []),
    }
    if output_type is not None:
        kwargs["output_type"] = AgentOutputSchema(output_type, strict_json_schema=False)
    return Agent(**kwargs)


def _usage_tokens(result) -> tuple[int | None, int | None]:
    wrapper = getattr(result, "context_wrapper", None)
    usage = getattr(wrapper, "usage", None) if wrapper is not None else None
    if usage is None:
        return None, None
    if isinstance(usage, dict):
        return (usage.get("input_tokens", usage.get("prompt_tokens")),
                usage.get("output_tokens", usage.get("completion_tokens")))
    return (getattr(usage, "input_tokens", None) or getattr(usage, "prompt_tokens", None),
            getattr(usage, "output_tokens", None) or getattr(usage, "completion_tokens", None))


def _log_llm_call(trace_id: str, agent: Agent, result, latency_ms: int) -> None:
    try:
        inp, out = _usage_tokens(result)
        db.execute(
            "insert into llm_calls(trace_id, agent, model, input_tokens, output_tokens, latency_ms)"
            " values (%s, %s, %s, %s, %s, %s)",
            (trace_id, getattr(agent, "name", ""), config.MODEL_NAME, inp, out, latency_ms),
        )
    except Exception:  # noqa: BLE001 — журнал не должен ронять ход
        pass


async def run_agent(agent: Agent, task, *, trace_id: str = "") -> dict:
    """Один Runner.run: доклад агента + журнал его tool-вызовов + llm_calls."""
    started = time.monotonic()
    result = await Runner.run(agent, task)
    _log_llm_call(trace_id, agent, result, int((time.monotonic() - started) * 1000))
    calls: list[dict] = []
    for item in result.new_items:
        kind = getattr(item, "type", "")
        raw = getattr(item, "raw_item", None)
        if kind == "tool_call_item" and raw is not None:
            calls.append({
                "call_id": getattr(raw, "call_id", ""),
                "name": getattr(raw, "name", ""),
                "arguments": str(getattr(raw, "arguments", ""))[:300],
            })
        elif kind == "tool_call_output_item":
            output = getattr(item, "output", None)
            if calls and "output" not in calls[-1]:
                calls[-1]["output"] = str(output)[:1000]
    return {
        "report": str(result.final_output),
        "tools": calls,
        "seconds": round(time.monotonic() - started, 2),
    }
