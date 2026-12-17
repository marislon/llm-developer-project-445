"""Оркестратор хода: план → гейт → доменные агенты → редактор → SSE.

Ход — один запрос абонента; оркестратор управляет запуском агентов и
собирает события хода для фронтенда.

TODO(контракты) — карточка действия (см. заготовку шага 3).
TODO(аудит) — аудит (шаг 4).
TODO(права) — права через PEP (шаги 5-6).
TODO(guardrail) — guardrail (шаг 7).
"""
from __future__ import annotations

import json
import uuid
from collections.abc import Awaitable, Callable

from app import editor as editor_mod
from app import llm
from app import planner as planner_mod
from app import workers as workers_mod

Emit = Callable[[dict], Awaitable[None]]


def _kb_sources(runs: list) -> list[str]:
    """Источники kb из tool-результатов — для события reply."""
    sources: list[str] = []
    for _, run in runs:
        for call in run.get("tools", []):
            if call.get("name") != "search_kb":
                continue
            try:
                out = json.loads(call.get("output", "{}"))
            except (TypeError, ValueError):
                continue
            for hit in out.get("results", []):
                src = hit.get("source")
                if src and src not in sources:
                    sources.append(src)
    return sources


async def run_turn(session, message: str, emit: Emit) -> None:
    session.trace_id = f"tr_{uuid.uuid4().hex[:12]}"

    # 1. план + гейт
    if session.planner is None:
        session.planner = planner_mod.build_planner()
    plan, session.thread = await planner_mod.next_plan(session.planner, session.thread, message)
    kept, dropped = planner_mod.gate(plan)
    for reason in dropped:
        session.trace.append(reason)
    await emit({"type": "plan", "agents": [s.agent for s in kept], "dropped": dropped})

    # 2. уточняющий вопрос — без агентов и редактора
    if not kept:
        text = plan.question or "Уточните, пожалуйста, что именно вы хотите узнать?"
        session.thread.append({"role": "assistant", "content": text})
        await emit({"type": "reply", "text": text, "sources": []})
        await emit({"type": "done"})
        return

    # 3. доменные агенты по шагам плана
    built = workers_mod.build_workers(session, tuple(dict.fromkeys(s.agent for s in kept)))
    runs = []
    for step in kept:
        run = await llm.run_agent(built[step.agent], step.task, trace_id=session.trace_id)
        runs.append((step.agent, run))

    # 4. редактор — единственный текст абоненту
    reply_run = await llm.run_agent(
        editor_mod.build_editor(session),
        editor_mod.editor_task(message, runs),
        trace_id=session.trace_id,
    )
    text = reply_run["report"]
    session.thread.append({"role": "assistant", "content": text})
    await emit({"type": "reply", "text": text, "sources": _kb_sources(runs)})
    await emit({"type": "done"})
