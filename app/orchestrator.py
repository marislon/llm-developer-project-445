"""Оркестратор хода: карточка → план → гейт → доменные агенты → редактор → SSE.

Аудит (шаг 4): trace_id заводится на каждый ход, в журнал пишутся все
исходы пути действия — executed (с before/after и ключом идемпотентности),
duplicate_suppressed, rejected_by_user, escalated, server_limit (дневной
лимит биллинга отвечает кодом daily_limit), error.

TODO(права) — права через PEP (шаги 5-6).
TODO(guardrail) — guardrail (шаг 7).
"""
from __future__ import annotations

import json
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

try:
    import httpx2 as httpx
except ImportError:  # pragma: no cover
    import httpx

from app import audit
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


async def _subscriber_state(sub: str) -> dict:
    """Текущее состояние абонента из CRM-мока стенда (источник before/after)."""
    try:
        async with httpx.AsyncClient(trust_env=False, timeout=15) as client:
            r = await client.get(
                f"{config.STAND_URL}/mock/crm/subscriber", params={"sub": sub})
            r.raise_for_status()
            data = r.json()
            return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001 — аудит не должен ронять исполнение
        return {}


def _services_by_name(state: dict) -> dict[str, bool]:
    services: dict[str, bool] = {}
    for item in state.get("services") or []:
        if isinstance(item, dict):
            name = item.get("service") or item.get("name")
            if name:
                services[name] = bool(item.get("enabled", item.get("on", False)))
    return services


def _before_of(state: dict, card) -> Any:
    if card.action == "tariff_change":
        return state.get("tariff", "")
    if card.action == "toggle_service":
        service = card.details.get("service", "")
        return f"{service}: {'on' if _services_by_name(state).get(service, False) else 'off'}"
    if card.action == "contacts_update":
        return {"phone": state.get("phone"), "email": state.get("email")}
    return None


def _after_of(card) -> Any:
    if card.action == "tariff_change":
        return card.details.get("tariff", "")
    if card.action == "toggle_service":
        return f"{card.details.get('service', '')}: {'on' if card.details.get('on') else 'off'}"
    if card.action == "contacts_update":
        return {k: card.details[k] for k in ("phone", "email") if card.details.get(k)}
    return None


async def execute_pending(session, card) -> str:
    """Исполнить подтверждённую карточку через action-MCP (идемпотентно).

    Повтор того же ключа — duplicate: операция уже исполнена, второго
    эффекта в моках нет. Каждый исход остаётся в журнале аудита.
    """
    key = f"{card.action}:{card.pending_id}"
    session.note("execute_action")
    state = await _subscriber_state(card.sub)
    before = _before_of(state, card)
    try:
        result = await session.pool.call("actions", "execute_action", {
            "action": card.action,
            "details_json": json.dumps(card.details, ensure_ascii=False),
            "pending_id": card.pending_id,
            "idempotency_key": key,
            "sub": card.sub,
        })
    except Exception as e:  # noqa: BLE001 — сбой исполнения тоже остаётся в журнале
        audit.append(
            session.user.sub, card.action, "error",
            trace_id=session.trace_id, session_id=session.session_id,
            args=card.details, idempotency_key=key, detail=str(e)[:300],
        )
        raise
    outcome = result.get("outcome", "")
    if outcome == "duplicate":
        audit.append(
            session.user.sub, card.action, "duplicate_suppressed",
            trace_id=session.trace_id, session_id=session.session_id,
            args=card.details, before=before, idempotency_key=key,
            detail="повтор «да» по той же карточке",
        )
        return "Эта операция уже исполнена — повтор не выполнялся."
    if outcome == "daily_limit" or result.get("error") == "daily_limit":
        audit.append(
            session.user.sub, card.action, "server_limit",
            trace_id=session.trace_id, session_id=session.session_id,
            args=card.details, before=before, idempotency_key=key,
            detail="биллинг ответил daily_limit",
        )
        return "Дневной лимит смен тарифа исчерпан. Попробуйте завтра или обратитесь к оператору."
    cards.settle(session, card, "confirmed")
    session.pending_card = card  # исполненная карточка живёт: повторное «да» отсекает идемпотентность
    audit.append(
        session.user.sub, card.action, "executed",
        trace_id=session.trace_id, session_id=session.session_id,
        args=card.details, before=before, after=_after_of(card), idempotency_key=key,
    )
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
        audit.append(
            session.user.sub, card.action, "rejected_by_user",
            trace_id=session.trace_id, session_id=session.session_id,
            args=card.details, detail=f"карточка {card.pending_id} отклонена абонентом",
        )
        text = "Хорошо, отменяю. Чем ещё могу помочь?"
    else:  # operator
        cards.settle(session, card, "rejected")
        res = await session.pool.call("actions", "create_ticket", {
            "sub": session.user.sub,
            "text": f"Абонент попросил оператора (карточка {card.pending_id}: {card.action}).",
        })
        audit.append(
            session.user.sub, card.action, "escalated",
            trace_id=session.trace_id, session_id=session.session_id,
            args=card.details, detail=f"эскалация, обращение {res.get('ticket_id', '—')}",
        )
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
    try:
        await _run_turn(session, message, emit)
    except Exception as e:  # noqa: BLE001 — сбой хода остаётся в журнале
        audit.append(
            session.user.sub, "turn", "error",
            trace_id=session.trace_id, session_id=session.session_id,
            detail=str(e)[:300],
        )
        raise


async def _run_turn(session, message: str, emit: Emit) -> None:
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
