"""Обёртки MCP-инструментов для агентов: JWT + барьеры + карточки + аудит.

Два барьера прав:
  wrap_tools — барьер 1: только инструменты из permissions.visible_tools;
  invoke — барьер 2: permissions.admit перед каждым вызовом (отказ с
    причиной уходит модели и пишется в аудит с исходом denied).

Политика карточки (шаг 6): подготовленная карточка проходит pep.prepare —
Deny PDP означает, что живой карточки нет: она закрывается denied,
модель получает отказ с reason.
Субъект sub скрыт от модели: в схему не попадает, в вызов подставляет
обёртка. Каждый вызов пишется в tool_calls (ok / error:код / bad_arguments / denied).
"""
from __future__ import annotations

import json
import time

from agents import FunctionTool
from agents.run_context import RunContextWrapper
from mcp.shared.exceptions import MCPError

from app import audit, cards, permissions, sessions
from app.sessions import Session
from core import config, db

CARD_TOOLS = ("prepare_tariff_change", "prepare_toggle_service", "prepare_contacts_update", "create_ticket")


def _trunc_json(value, limit: int = 300) -> str:
    """Аргументы в JSON, обрезанные: в журнале нет простыней."""
    text = json.dumps(value, ensure_ascii=False)
    if len(text) <= limit:
        return text
    return json.dumps({"truncated": text[:limit]}, ensure_ascii=False)


def _log_tool(session: Session, name: str, args, outcome: str, started: float) -> None:
    """Каждый tool-вызов модели — в tool_calls (учебный стенд: синхронный SQL)."""
    try:
        latency_ms = int((time.monotonic() - started) * 1000)
        db.execute(
            "insert into tool_calls(trace_id, tool, args, outcome, latency_ms)"
            " values (%s, %s, %s, %s, %s)",
            (session.trace_id, name, _trunc_json(args), outcome, latency_ms),
        )
    except Exception:  # noqa: BLE001 — журнал не должен ронять вызов
        pass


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
        started = time.monotonic()
        try:
            args = json.loads(input_json) if input_json and input_json.strip() else {}
        except (TypeError, ValueError):
            _log_tool(session, name, input_json[:300], "bad_arguments", started)
            return json.dumps(
                {"error": "bad_arguments", "detail": "аргументы — не JSON; повтори вызов по схеме"},
                ensure_ascii=False,
            )
        # барьер 2: допуск «субъект, операция, объект» в момент вызова —
        # до подстановки субъекта, чтобы чужой ключ идентичности не прошёл
        decision = permissions.admit(sessions.allowlist_of(session), name, args)
        if not decision.allowed:
            _log_tool(session, name, args, "denied", started)
            audit.append(
                session.user.sub, name, "denied",
                trace_id=session.trace_id, session_id=session.session_id,
                args=args, detail=decision.reason,
            )
            return json.dumps({"error": "denied", "reason": decision.reason}, ensure_ascii=False)
        # субъект вызова — из сессии, не из аргументов модели
        if name in CARD_TOOLS and "sub" not in args:
            args["sub"] = session.user.sub
        session.note(name)
        try:
            result = await session.pool.call(session.pool.resource_of(name), name, args)
        except MCPError as e:
            _log_tool(session, name, args, f"error:{getattr(e, 'code', '')}", started)
            data = e.data if isinstance(e.data, dict) else {}
            return json.dumps(
                {"error": getattr(e, "message", "tool_failed")[:60], **data},
                ensure_ascii=False,
            )
        except Exception as e:  # noqa: BLE001 — сбой сервера становится данными для модели
            _log_tool(session, name, args, "error", started)
            return json.dumps({"error": "tool_failed", "detail": str(e)[:160]}, ensure_ascii=False)
        # крючок prepare_*: карточка становится живой только с Allow PDP
        if name.startswith("prepare_") and isinstance(result, dict) and result.get("ok") and result.get("view"):
            card = cards.create(session, result["action"], result.get("details", {}), result["view"])
            pdp = await sessions.pep_of(session).prepare(card)
            if not pdp.allowed:
                cards.settle(session, card, "denied")
                _log_tool(session, name, args, "denied", started)
                audit.append(
                    session.user.sub, name, "denied",
                    trace_id=session.trace_id, session_id=session.session_id,
                    args=card.details, detail=f"PDP Prepare Deny: {pdp.reason}",
                )
                return json.dumps(
                    {
                        "error": "denied",
                        "reason": pdp.reason,
                        "detail": "Политика не разрешила подготовку — перескажи абоненту отказ.",
                    },
                    ensure_ascii=False,
                )
            _log_tool(session, name, args, "ok", started)
            return json.dumps(
                {
                    "card_created": True,
                    "card": card.public_view(config.CARD_TTL_SEC),
                    "next": "Карточка готова. Перескажи абоненту, что изменится, и спроси подтверждение: да или нет.",
                },
                ensure_ascii=False,
            )
        _log_tool(session, name, args, "ok", started)
        return json.dumps(result, ensure_ascii=False)

    return FunctionTool(
        name=name,
        description=session.pool.tool_description(name),
        params_json_schema=_model_schema(session, name),
        on_invoke_tool=invoke,
    )


def wrap_tools(session: Session, names: list[str]) -> list[FunctionTool]:
    """Барьер 1: собрать обёртки только для видимых сессии инструментов."""
    known = set(session.pool.tool_names())
    allowed = permissions.visible_tools(sessions.allowlist_of(session), list(names))
    return [wrap_mcp_tool(session, n) for n in allowed if n in known]
