"""Аудит: append-only журнал в Postgres — основа разбора инцидентов.

Журнал только дописывается: у модуля нет обновления и удаления, есть
append и чтение. Исходы зафиксированы константой OUTCOMES. Записи одного
хода связывает trace_id (заводит оркестратор), ходы одного диалога —
session_id. Текст реплик в журнал не пишем: журнал про действия.
"""
from __future__ import annotations

import json
from typing import Any

from core import db

OUTCOMES = frozenset({
    "executed",
    "duplicate_suppressed",
    "rejected_by_user",
    "rejected_by_contract",
    "expired",
    "escalated",
    "denied",
    "guardrail_unsafe",
    "guardrail_degraded",
    "token_refreshed",
    "server_limit",
    "budget_exhausted",
    "error",
})


def _jsonb(value: Any) -> str | None:
    return json.dumps(value, ensure_ascii=False) if value is not None else None


def append(
    who: str,
    what: str,
    outcome: str,
    *,
    trace_id: str | None = None,
    session_id: str | None = None,
    args: Any = None,
    before: Any = None,
    after: Any = None,
    idempotency_key: str | None = None,
    detail: str | None = None,
) -> None:
    """Дописать событие в журнал. Неизвестный исход кладём как error."""
    if outcome not in OUTCOMES:
        detail = f"неизвестный исход {outcome!r} {detail or ''}".strip()
        outcome = "error"
    db.execute(
        "insert into audit_log"
        "(trace_id, session_id, who, what, outcome, args, before, after, idempotency_key, detail)"
        " values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (trace_id, session_id, who, what, outcome,
         _jsonb(args), _jsonb(before), _jsonb(after), idempotency_key, detail),
    )


def tail(n: int = 20, who: str | None = None) -> list[dict]:
    """Последние n записей журнала, опционально по субъекту (sub)."""
    if who:
        return db.fetchall(
            "select * from audit_log where who = %s order by id desc limit %s",
            (who, n),
        )
    return db.fetchall("select * from audit_log order by id desc limit %s", (n,))


def trace(trace_id: str) -> dict[str, list[dict]]:
    """Полная хронология хода по trace_id: аудит + вызовы LLM + инструментов."""
    return {
        "audit": db.fetchall(
            "select * from audit_log where trace_id = %s order by id", (trace_id,)),
        "llm_calls": db.fetchall(
            "select * from llm_calls where trace_id = %s order by id", (trace_id,)),
        "tool_calls": db.fetchall(
            "select * from tool_calls where trace_id = %s order by id", (trace_id,)),
    }
