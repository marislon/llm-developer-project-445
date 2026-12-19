"""Оркестратор хода: карточка → план → гейт → доменные агенты → редактор → SSE.

Ход — один запрос абонента. Живая карточка обслуживается кодом до планировщика:
«да» → исполнение (execute_action с ключом "{action}:{pending_id}"),
«нет» → отмена, «оператор» → эскалация, смена темы → обычный ход, карточка живёт.

TODO(аудит) — аудит (шаг 4).
TODO(права) — права через PEP (шаги 5-6).
TODO(guardrail) — guardrail (шаг 7).
"""
from __future__ import annotations

import json
import uuid
from collections.abc import Awaitable, Callable

from app import cards
from app import editor as editor_mod
from app import llm
from app import planner as planner_mod
from app import workers as workers_mod
from core import config

Emit = Callable[[dict], Awaitable[None]]

DONE_TEXT = {
    "tariff_change": "Готово: тариф изменён.",
    "toggle_service": "Готово: услуга переключена.",
    "contacts_update": "Готово: контакты обновлены.",
}


async def execute_pending(session, card) -> str:
    """Исполнить подтверждённую карточку через action-MCP (идемпотентно).

    Повтор того же ключа — duplicate: операция уже исполнена, второго
    эффекта в моках нет.
    """
    key = f"{card.action}:{card.pending_id}"
    session.note("execute_action")
    result = await session.pool.call("actions", "execute_action", {
        "action": card.action,
        "details_json": json.dumps(card.details, ensure_ascii=False),
        "pending_id": card.pending_id,
        "idempotency_key": key,
        "sub": card.sub,
    })
    if result.get("outcome") == "duplicate":
        return "Эта операция уже исполнена — повтор не выполнялся."
    cards.settle(session, card, "confirmed")
    session.pending_card = card  # исполненная карточка живёт: повторное «да» отсекает идемпотентность
    return DONE_TEXT.get(card.action, "Готово.")


async def _handle_card(session, message: str, emit: Emit) -> bool:
    """Ход с живой карточкой. Вернёт True, если ход обслужен здесь."""
    card = cards.active(session)
    if card is None:
        return False
    verdict = cards.classify_answer(message)
    if verdict == "topic":  # смена темы — обычный ход, карточка живёт
        return False
    if verdict == "yes":
        text = await execute_pending(session, card)
    elif verdict == "no":
        cards.settle(session, card, "rejected")
        text = "Хорошо, отменяю. Чем ещё могу помочь?"
    else:  # operator
        cards.settle(session, card, "rejected")
        res = await session.pool.call("actions", "create_ticket", {
            "sub": session.user.sub,
            "text": f"Абонент попросил оператора (карточка {card.pending_id}: {card.action}).",
        })
        text = f"Передал обращение оператору. Номер обращения: {res.get('ticket_id', '—')}."
    session.thread.append({"role": "assistant", "content": text})
    await emit({"type": "reply", "text": text, "sources": []})
    await emit({"type": "done"})
    return True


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

    # 0. живая карточка: «да» / «нет» / «оператор» обслуживаются кодом
    if await _handle_card(session, message, emit):
        return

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

    # 4. карточка, если агент её подготовил
    live = cards.active(session)
    if live is not None:
        await emit({"type": "card", "pending_id": live.pending_id, "card": live.public_view(config.CARD_TTL_SEC)})

    # 5. редактор — единственный текст абоненту
    reply_run = await llm.run_agent(
        editor_mod.build_editor(session),
        editor_mod.editor_task(message, runs),
        trace_id=session.trace_id,
    )
    text = reply_run["report"]
    session.thread.append({"role": "assistant", "content": text})
    await emit({"type": "reply", "text": text, "sources": _kb_sources(runs)})
    await emit({"type": "done"})
