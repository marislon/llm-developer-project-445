"""Обёртки MCP-инструментов для агентов: вызов с JWT + учёт трейса + карточки.

Крючок prepare_*: успешная подготовка ({"ok": true, ..., "view"}) создаёт
карточку через app/cards.py; модель получает «карточка готова, спроси да/нет».

Субъект sub скрыт от модели: в схему не попадает, в вызов подставляет обёртка
(session.user.sub). Ошибка MCP-сервера (MCPError с data) — JSON tool-результат
с подсказками для модели.

TODO(аудит): каждый tool-вызов модели → таблицу tool_calls
  (trace_id, tool, args — обрезанные, outcome, latency_ms).

TODO(права): два барьера —
  wrap_tools: фильтровать имена через permissions.visible_tools;
  invoke: permissions.admit(session.allowlist, name, args) перед вызовом;
  подготовленную карточку проводить через pep.prepare.
"""
from __future__ import annotations

import json

from agents import FunctionTool
from agents.run_context import RunContextWrapper
from mcp.shared.exceptions import MCPError

from app import cards
from app.sessions import Session
from core import config

CARD_TOOLS = ("prepare_tariff_change", "prepare_toggle_service", "prepare_contacts_update", "create_ticket")


def _model_schema(session: Session, name: str) -> dict:
    """Схема инструмента для модели: субъект sub не показывается."""
    schema = dict(session.pool.tool_schema(name))
    props = schema.get("properties") or {}
    if name in CARD_TOOLS and "sub" in props:
        schema["properties"] = {k: v for k, v in props.items() if k != "sub"}
        schema["required"] = [r for r in schema.get("required", []) if r != "sub"]
    return schema


def wrap_mcp_tool(session: Session, name: str) -> FunctionTool:
    """Обёртка одного MCP-инструмента для агента этой сессии."""

    async def invoke(ctx: RunContextWrapper, input_json: str) -> str:
        try:
            args = json.loads(input_json) if input_json and input_json.strip() else {}
        except (TypeError, ValueError):
            return json.dumps(
                {"error": "bad_arguments", "detail": "аргументы — не JSON; повтори вызов по схеме"},
                ensure_ascii=False,
            )
        # субъект вызова — из сессии, не из аргументов модели
        if name in CARD_TOOLS and "sub" not in args:
            args["sub"] = session.user.sub
        session.note(name)
        try:
            result = await session.pool.call(session.pool.resource_of(name), name, args)
        except MCPError as e:
            data = e.data if isinstance(e.data, dict) else {}
            return json.dumps(
                {"error": getattr(e, "message", "tool_failed")[:60], **data},
                ensure_ascii=False,
            )
        except Exception as e:  # noqa: BLE001 — сбой сервера становится данными для модели
            return json.dumps({"error": "tool_failed", "detail": str(e)[:160]}, ensure_ascii=False)
        # крючок prepare_*: карточка готова — модель просит подтверждение
        if name.startswith("prepare_") and isinstance(result, dict) and result.get("ok") and result.get("view"):
            card = cards.create(session, result["action"], result.get("details", {}), result["view"])
            return json.dumps(
                {
                    "card_created": True,
                    "card": card.public_view(config.CARD_TTL_SEC),
                    "next": "Карточка готова. Перескажи абоненту, что изменится, и спроси подтверждение: да или нет.",
                },
                ensure_ascii=False,
            )
        return json.dumps(result, ensure_ascii=False)

    return FunctionTool(
        name=name,
        description=session.pool.tool_description(name),
        params_json_schema=_model_schema(session, name),
        on_invoke_tool=invoke,
    )


def wrap_tools(session: Session, names: list[str]) -> list[FunctionTool]:
    """Собрать обёртки для перечня имён (какие имена давать — решает код)."""
    known = set(session.pool.tool_names())
    return [wrap_mcp_tool(session, n) for n in names if n in known]
