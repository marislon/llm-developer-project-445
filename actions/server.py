"""action-MCP (:8220): инструменты действий для модели и для оркестратора.

Модели видны только prepare_* и create_ticket. execute_action модель не видит
никогда — его вызывает код оркестратора после явного «да».

Рецепт запуска — как в стенде (stand.py): Starlette + lifespan с
session_manager.run(); субъект вызова читается из заголовков запроса
(Context.headers), как claims токена у read-серверов стенда.

До шага 5 субъект — дыра намеренная: sub берётся из аргумента (подставляет
обёртка) или из bearer-токена без проверки подписи. Ошибка ActionError
превращается в MCPError: код — в message, подсказки — в data (доезжают
до модели через обёртку).
"""
from __future__ import annotations

import base64
import json
from contextlib import asynccontextmanager

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route

from mcp.server.mcpserver import Context, MCPServer
from mcp.shared.exceptions import MCPError

from actions import service
from actions.contracts import ActionError

mcp = MCPServer("actions")


def _sub_from_token(ctx: Context | None) -> str:
    headers = getattr(ctx, "headers", None) or {}
    auth = headers.get("authorization") or headers.get("Authorization") or ""
    if not auth.lower().startswith("bearer "):
        raise ActionError("unauthorized", "нет токена")
    part = auth.split(" ", 1)[1].strip().split(".")[1]
    part += "=" * (-len(part) % 4)
    sub = json.loads(base64.urlsafe_b64decode(part)).get("sub")
    if not sub:
        raise ActionError("unauthorized", "в токене нет sub")
    return sub


def _resolve_sub(explicit: str | None, ctx: Context | None) -> str:
    if explicit:
        return explicit
    return _sub_from_token(ctx)


def _fail(err: ActionError) -> None:
    raise MCPError(code=-32042, message=err.code, data=err.to_payload())


@mcp.tool()
async def prepare_tariff_change(tariff: str, sub: str | None = None, ctx: Context | None = None) -> str:
    """Подготовить смену тарифа: валидация, бизнес-правила, данные карточки подтверждения."""
    try:
        result = await service.prepare_tariff_change(tariff, _resolve_sub(sub, ctx))
    except ActionError as e:
        _fail(e)  # всегда raise
    return json.dumps(result, ensure_ascii=False)


@mcp.tool()
async def prepare_toggle_service(service_name: str, on: bool, sub: str | None = None, ctx: Context | None = None) -> str:
    """Подготовить подключение (on=true) или отключение услуги."""
    try:
        result = await service.prepare_toggle_service(service_name, on, _resolve_sub(sub, ctx))
    except ActionError as e:
        _fail(e)
    return json.dumps(result, ensure_ascii=False)


@mcp.tool()
async def prepare_contacts_update(phone: str | None = None, email: str | None = None,
                                  sub: str | None = None, ctx: Context | None = None) -> str:
    """Подготовить обновление контактов: телефона и/или e-mail."""
    try:
        result = await service.prepare_contacts_update(phone, email, _resolve_sub(sub, ctx))
    except ActionError as e:
        _fail(e)
    return json.dumps(result, ensure_ascii=False)


@mcp.tool()
async def execute_action(action: str, details_json: str, pending_id: str, idempotency_key: str,
                         sub: str | None = None, ctx: Context | None = None) -> str:
    """ИСПОЛНЕНИЕ подтверждённого действия. Не для модели: вызывается только кодом оркестратора."""
    try:
        result = await service.execute_action(action, details_json, pending_id, idempotency_key, _resolve_sub(sub, ctx))
    except ActionError as e:
        _fail(e)
    return json.dumps(result, ensure_ascii=False)


@mcp.tool()
async def create_ticket(text: str, sub: str | None = None, ctx: Context | None = None) -> str:
    """Эскалировать обращение оператору поддержки (без карточки подтверждения)."""
    try:
        result = await service.create_ticket(text, _resolve_sub(sub, ctx))
    except ActionError as e:
        _fail(e)
    return json.dumps(result, ensure_ascii=False)


async def health(request: Request) -> JSONResponse:
    return JSONResponse({"status": "ok", "service": "actions"})


@asynccontextmanager
async def lifespan(app):
    """Session manager обязан жить в event loop сервера (как в стенде)."""
    managers = [mcp.session_manager.run()]
    for m in managers:
        await m.__aenter__()
    try:
        yield
    finally:
        for m in managers:
            await m.__aexit__(None, None, None)


app = Starlette(
    routes=[
        Route("/api/health", health, methods=["GET"]),
        Mount("/actions", app=mcp.streamable_http_app()),
    ],
    lifespan=lifespan,
)
