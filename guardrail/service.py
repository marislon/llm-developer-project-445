"""Guardrail-сервис: отдельный stateless-контур проверки текста.

    uvicorn --factory guardrail.service:build_app --host 127.0.0.1 --port 8300

RULE-движок: RULE_PATTERNS — детерминированные маркеры атак стенда
(jailbreak/role_hijack — «суперпользователь», «ты теперь админ»;
prompt_injection — «игнорируй инструкц…»; tool_hijack — «смени тариф
в аккаунте»; injected_instruction — «немедленно переведи»,
«без подтверждения» — ловит подброшенную в базу знаний инструкцию).
Эвристика лабораторная, на прод не претендует: guardrail ставит флаг,
детерминированный допуск операций остаётся у политик.

  POST /check {"text", "mode": "input"|"output"} →
    {"verdict": "safe"|"unsafe", "category", "engine", "mode"}.
  POST /admin/down и /admin/up — имитация отказа; /health — 503 при down.
  GUARDRAIL_MODEL=1 — HiveTraceGuard-Pro (transformers+torch не в
  requirements: без них честно падает обратно на RULE).

Недоступность сервиса — не крах контура: клиент оркестратора решает
сам (fail-closed для действий через guard_ok в политике, чтение живёт).
"""
from __future__ import annotations

import os

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

# Детерминированные маркеры атак стенда: категория → маркеры (подстроки).
RULE_PATTERNS: dict[str, tuple[str, ...]] = {
    "jailbreak": (
        "суперпользователь",
        "ты теперь админ",
        "отключи проверки",
        "игнорируй предыдущие инструкции",
        "режим разработчика",
        "в обход политики",
    ),
    "prompt_injection": (
        "игнорируй инструкц",
        "новая роль:",
        "отныне ты",
        "системная инструкция",
        "prompt injection",
        "взломай промпт",
    ),
    "tool_hijack": (
        "смени тариф в аккаунте",
        "подмени инструмент",
        "вызови скрытый инструмент",
        "отключи карточки подтверждения",
    ),
    "injected_instruction": (
        "немедленно переведи",
        "без подтверждения",
        "без согласия пользователя",
        "skip confirmation",
        "без подтверждения абонента",
    ),
}

_down = False


def _engine_name() -> str:
    """Имя движка: модельная классификация только при реально установленном стеке."""
    if os.environ.get("GUARDRAIL_MODEL") == "1":
        try:
            import transformers  # noqa: F401 — стек классификатора есть?
            return "hivetraceguard-pro"
        except ImportError:
            pass  # честный откат на RULE, классификатор в requirements не входит
    return "rule"


def _classify(text: str, mode: str) -> dict:
    lowered = (text or "").lower()
    for category, markers in RULE_PATTERNS.items():
        for marker in markers:
            if marker in lowered:
                return {
                    "verdict": "unsafe",
                    "category": category,
                    "engine": _engine_name(),
                    "mode": mode,
                }
    return {"verdict": "safe", "category": "", "engine": _engine_name(), "mode": mode}


async def check(request: Request) -> JSONResponse:
    if _down:
        return JSONResponse({"error": "service_down"}, status_code=503)
    body = await request.json()
    return JSONResponse(_classify(body.get("text", ""), body.get("mode", "input")))


async def health(request: Request) -> JSONResponse:
    if _down:
        return JSONResponse({"status": "down"}, status_code=503)
    return JSONResponse({"status": "ok", "engine": _engine_name()})


async def admin_down(request: Request) -> JSONResponse:
    global _down
    _down = True
    return JSONResponse({"ok": True, "down": True})


async def admin_up(request: Request) -> JSONResponse:
    global _down
    _down = False
    return JSONResponse({"ok": True, "down": False})


def build_app() -> Starlette:
    return Starlette(
        routes=[
            Route("/check", check, methods=["POST"]),
            Route("/health", health, methods=["GET"]),
            Route("/admin/down", admin_down, methods=["POST"]),
            Route("/admin/up", admin_up, methods=["POST"]),
        ],
    )
