"""Идемпотентность исполнения: ключ занят только успешным исходом.

Таблица idempotency (db/000_init.sql) общая с бизнес-моками: биллинг при
исполнении смены тарифа занимает ключ сам. Поэтому вставка здесь — с
on conflict do nothing: повтор не падает, второго эффекта нет, а
неудачный исход (исключение из fn) ключ не занимает — повтор возможен.
"""
from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from typing import Any

from core import db

# исходы, при которых операция считается состоявшейся и ключ занимается
SUCCESS_OUTCOMES = frozenset({"executed", "toggled", "updated"})


async def execute(key: str, sub: str, action: str, fn: Callable[[], Awaitable[dict]]) -> dict[str, Any]:
    """Выполнить fn один раз на ключ; повтор того же ключа — duplicate."""
    row = db.fetchone("select result from idempotency where key = %s", (key,))
    if row is not None:
        stored = dict(row["result"] or {})
        stored["outcome"] = "duplicate"
        return stored
    payload = dict(await fn())
    if payload.get("outcome") in SUCCESS_OUTCOMES:
        db.execute(
            "insert into idempotency(key, sub, action, result) values (%s, %s, %s, %s)"
            " on conflict (key) do nothing",
            (key, sub, action, json.dumps(payload, ensure_ascii=False)),
        )
    return payload
