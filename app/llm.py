"""Сборка агентов на модели из .env + учёт LLM-вызовов.

TODO(аудит): в run_agent — INSERT в llm_calls: trace_id, имя агента,
  модель, токены (result.context_wrapper.usage), латентность.

TODO(failover): если llm_pool.enabled() — запуск через
  llm_pool.run_with_failover, в llm_calls — фактический провайдер.
"""
from __future__ import annotations

import time

from agents import Agent, AgentOutputSchema, Runner

from core import config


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


async def run_agent(agent: Agent, task, *, trace_id: str = "") -> dict:
    """Один Runner.run: доклад агента + журнал его tool-вызовов."""
    started = time.monotonic()
    result = await Runner.run(agent, task)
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