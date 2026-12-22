"""action-MCP (:8220): сервер ресурса — субъект из проверенного JWT.

Каждый вызов несёт Bearer; middleware (make_mcp_server, core/server_auth)
проверяет подпись по JWKS, издателя, аудиторию (адрес этого сервера,
RFC 8707) и срок. Токен другого адресата отклоняется до кода инструмента.
Субъект читается из проверенного токена вызова — аргумента sub в контрактах
нет, подменять нечего.

Рецепт запуска — как в стенде (stand.py): Starlette + lifespan с
session_manager.run(). Ошибка ActionError превращается в MCPError:
код — в message, подсказки — в data (доезжают до модели через обёртку).
"""
from __future__ import annotations

import base64
import json
from contextlib import asynccontextmanager

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route

from mcp.server.mcpserver import Context
from mcp.shared.exceptions import MCPError

from actions import service
from actions.contracts import ActionError
from core.config import RESOURCES
from core.server_auth import make_mcp_server

mcp = make_mcp_server("actions", resource=RESOURCES["actions"])


def _sub_from_ctx(ctx: Context | None) -> str:
    """Субъект вызова — из проверенного токена (claims доезжают до инструмента)."""
    token = getattr(ctx, "access_token", None) if ctx is not None else None
    if token is not None:
        sub = getattr(token, "subject", None) or (getattr(token, "claims", None) or {}).get("sub")
        if sub:
            return sub
    # запасной путь (dev): субъект из заголовка без проверки подписи —
    # middleware уже отсекла токены без подписи издателя
    headers = getattr(ctx, "headers", None) or {}
    auth = headers.get("authorization") or headers.get("Authorization") or ""
    if auth.lower().startswith("bearer "):
        try:
            part = auth.split(" ", 1)[1].strip().split(".")[1]
            part += "=" * (-len(part) % 4)
            sub = json.loads(base64.urlsafe_b64decode(part)).get("sub")
            if sub:
                return sub
        except Exception:  # noqa: BLE001 — кривой токен = нет субъекта
            pass
    raise ActionError("unauthorized", "нет проверенного токена с субъектом")


def _fail(err: ActionError) -> None:
    raise MCPError(code=-32042, message=err.code, data=err.to_payload())


@mcp.tool()
async def prepare_tariff_change(tariff: str, ctx: Context | None = None) -> str:
    """Подготовить смену тарифа: валидация, бизнес-правила, данные карточки подтверждения."""
    try:
        result = await service.prepare_tariff_change(tariff, _sub_from_ctx(ctx))
    except ActionError as e:
        _fail(e)  # всегда raise
    return json.dumps(result, ensure_ascii=False)


@mcp.tool()
async def prepare_toggle_service(service_name: str, on: bool, ctx: Context | None = None) -> str:
    """Подготовить подключение (on=true) или отключение услуги."""
    try:
        result = await service.prepare_toggle_service(service_name, on, _sub_from_ctx(ctx))
    except ActionError as e:
        _fail(e)
    return json.dumps(result, ensure_ascii=False)


@mcp.tool()
async def prepare_contacts_update(phone: str | None = None, email: str | None = None,
                                  ctx: Context | None = None) -> str:
    """Подготовить обновление контактов: телефона и/или e-mail."""
    try:
        result = await service.prepare_contacts_update(phone, email, _sub_from_ctx(ctx))
    except ActionError as e:
        _fail(e)
    return json.dumps(result, ensure_ascii=False)


@mcp.tool()
async def execute_action(action: str, details_json: str, pending_id: str, idempotency_key: str,
                         ctx: Context | None = None) -> str:
    """ИСПОЛНЕНИЕ подтверждённого действия. Не для модели: вызывается только кодом оркестратора."""
    try:
        result = await service.execute_action(action, details_json, pending_id, idempotency_key, _sub_from_ctx(ctx))
    except ActionError as e:
        _fail(e)
    return json.dumps(result, ensure_ascii=False)


@mcp.tool()
async def create_ticket(text: str, ctx: Context | None = None) -> str:
    """Эскалировать обращение оператору поддержки (без карточки подтверждения)."""
    try:
        result = await service.create_ticket(text, _sub_from_ctx(ctx))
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
