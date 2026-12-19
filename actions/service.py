"""Действия: prepare_* (валидация + карточка) и исполнение через REST-моки стенда.

Исполнение идёт только через execute_action и только с ключом идемпотентности:
повтор того же ключа — duplicate, второго эффекта в моках нет.
"""
from __future__ import annotations

import json

try:
    import httpx2 as httpx
except ImportError:  # pragma: no cover
    import httpx

from actions.contracts import (
    ActionError,
    normalize_email,
    normalize_phone,
    normalize_service,
    normalize_tariff,
)
from app import idempotency
from core import config

# ── MOCK API стенда (services/rest.py) ───────────────────────────────────
MOCK = config.STAND_URL
BILLING_TARIFF_CHANGE_URL = f"{MOCK}/mock/billing/tariff-change"
CRM_TOGGLE_SERVICE_URL = f"{MOCK}/mock/crm/toggle-service"
CRM_CONTACTS_URL = f"{MOCK}/mock/crm/contacts"
CRM_SUBSCRIBER_URL = f"{MOCK}/mock/crm/subscriber"
CRM_TARIFFS_URL = f"{MOCK}/mock/crm/tariffs"
TICKETS_CREATE_URL = f"{MOCK}/mock/tickets/create"

# Запасные справочники, если мок не отвечает.
FALLBACK_TARIFFS = ["Базовый", "Семейный", "Игровой"]
FALLBACK_SERVICES = ["Музыка", "Интернет-пакет", "SMS"]

TARIFF_CHANGE = "tariff_change"
TOGGLE_SERVICE = "toggle_service"
CONTACTS_UPDATE = "contacts_update"


async def _get_json(url: str, params: dict | None = None) -> dict:
    async with httpx.AsyncClient(trust_env=False, timeout=15) as client:
        r = await client.get(url, params=params or {})
        r.raise_for_status()
        return r.json()


async def _post_json(url: str, payload: dict) -> dict:
    async with httpx.AsyncClient(trust_env=False, timeout=15) as client:
        r = await client.post(url, json=payload)
        r.raise_for_status()
        return r.json() if r.content else {}


async def _tariff_catalog() -> tuple[list[str], dict[str, float], set[str]]:
    """(названия, цены, недоступные) — из каталога CRM, при сбое — константы."""
    try:
        data = await _get_json(CRM_TARIFFS_URL)
        items = data.get("tariffs") if isinstance(data, dict) else data
        names, prices, blocked = [], {}, set()
        for item in items or []:
            if isinstance(item, str):
                names.append(item)
            else:
                names.append(item["name"])
                if item.get("price_rub") is not None:
                    prices[item["name"]] = float(item["price_rub"])
                if item.get("available") is False:
                    blocked.add(item["name"])
        if names:
            return names, prices, blocked
    except Exception:  # noqa: BLE001 — сбой мока: константы, сессия не роняется
        pass
    return FALLBACK_TARIFFS, {}, set()


async def _subscriber(sub: str) -> dict:
    return await _get_json(CRM_SUBSCRIBER_URL, {"sub": sub})


async def _current_tariff(sub: str) -> str:
    data = await _subscriber(sub)
    return data.get("tariff", "")


async def _service_catalog(sub: str) -> tuple[list[str], dict[str, bool]]:
    """(названия услуг, состояния enabled) — из профиля абонента."""
    try:
        data = await _subscriber(sub)
        items = data.get("services") or []
        names, states = [], {}
        for item in items:
            if isinstance(item, str):
                names.append(item)
                states[item] = False
            else:
                name = item.get("service") or item.get("name")
                if not name:
                    continue
                names.append(name)
                states[name] = bool(item.get("enabled", item.get("on", False)))
        if names:
            return names, states
    except Exception:  # noqa: BLE001
        pass
    return FALLBACK_SERVICES, {s: False for s in FALLBACK_SERVICES}


# ── prepare_*: валидация + бизнес-правила + представление карточки ───────

async def prepare_tariff_change(tariff: str, sub: str) -> dict:
    available, prices, blocked = await _tariff_catalog()
    exact = normalize_tariff(tariff, available)  # unknown_tariff + available
    if exact in blocked:
        raise ActionError("tariff_not_available", f"Тариф {exact} сейчас недоступен для подключения")
    current = await _current_tariff(sub)
    if exact == current:
        raise ActionError("same_tariff", f"Абонент уже на тарифе «{exact}»", {"current": current})
    view = {"что": "Смена тарифа", "с": current or "неизвестно", "на": exact}
    if exact in prices:
        view["абонентская_плата_в_месяц"] = prices[exact]
    return {"ok": True, "action": TARIFF_CHANGE, "details": {"tariff": exact}, "view": view}


async def prepare_toggle_service(service: str, on: bool, sub: str) -> dict:
    available, states = await _service_catalog(sub)
    exact = normalize_service(service, available)  # unknown_service + available
    currently_on = states.get(exact, False)
    if on and currently_on:
        raise ActionError("service_already_on", f"Услуга «{exact}» уже подключена")
    if not on and not currently_on:
        raise ActionError("service_already_off", f"Услуга «{exact}» уже отключена")
    view = {"что": "Подключение услуги" if on else "Отключение услуги", "услуга": exact}
    return {"ok": True, "action": TOGGLE_SERVICE, "details": {"service": exact, "on": on}, "view": view}


async def prepare_contacts_update(phone: str | None, email: str | None, sub: str) -> dict:
    if not phone and not email:
        raise ActionError("nothing_to_update", "Укажи телефон или e-mail", {"expected": ["phone", "email"]})
    norm_phone = normalize_phone(phone) if phone else None  # invalid_phone
    norm_email = normalize_email(email) if email else None  # invalid_email
    view = {"что": "Обновление контактов"}
    details: dict = {}
    if norm_phone:
        view["телефон"] = norm_phone
        details["phone"] = norm_phone
    if norm_email:
        view["email"] = norm_email
        details["email"] = norm_email
    return {"ok": True, "action": CONTACTS_UPDATE, "details": details, "view": view}


# ── исполнение: только через execute_action, только с ключом ─────────────

async def _exec_tariff_change(payload: dict) -> dict:
    # идемпотентность и лимит — на стороне биллинга: барьеров два
    return await _post_json(BILLING_TARIFF_CHANGE_URL, {
        "sub": payload["sub"],
        "tariff": payload["tariff"],
        "idempotency_key": payload["idempotency_key"],
    })


async def _exec_toggle_service(payload: dict) -> dict:
    return await _post_json(CRM_TOGGLE_SERVICE_URL, {
        "sub": payload["sub"],
        "service": payload["service"],
        "enabled": bool(payload.get("on", True)),
    })


async def _exec_contacts_update(payload: dict) -> dict:
    body = {"sub": payload["sub"]}
    if payload.get("phone"):
        body["phone"] = payload["phone"]
    if payload.get("email"):
        body["email"] = payload["email"]
    return await _post_json(CRM_CONTACTS_URL, body)


EXECUTORS = {
    TARIFF_CHANGE: _exec_tariff_change,
    TOGGLE_SERVICE: _exec_toggle_service,
    CONTACTS_UPDATE: _exec_contacts_update,
}


async def execute_action(action: str, details_json: str, pending_id: str, idempotency_key: str, sub: str) -> dict:
    """Исполнение подтверждённой карточки; повтор ключа — duplicate без эффекта."""
    if action not in EXECUTORS:
        raise ActionError("unknown_action", f"Неизвестное действие: {action!r}",
                          {"available": sorted(EXECUTORS)})
    try:
        details = json.loads(details_json or "{}")
    except (TypeError, ValueError):
        raise ActionError("bad_details", "details_json — не JSON; повтори вызов")
    if not idempotency_key:
        raise ActionError("missing_key", "Нет ключа идемпотентности")

    async def _run() -> dict:
        payload = dict(details)
        payload["sub"] = sub
        if action == TARIFF_CHANGE:
            payload["idempotency_key"] = idempotency_key
        response = await EXECUTORS[action](payload)
        return dict(response or {})

    return await idempotency.execute(idempotency_key, sub, action, _run)


async def create_ticket(text: str, sub: str) -> dict:
    """Эскалация без карточки: обращение уходит в очередь тикетов (под аудит)."""
    if not (text or "").strip():
        raise ActionError("empty_ticket", "Пустой текст обращения", {"expected": "текст обращения"})
    text = text.strip()
    data = await _post_json(TICKETS_CREATE_URL, {"sub": sub, "subject": text[:80], "note": text})
    return {"ok": True, "action": "create_ticket", "ticket_id": data.get("id") or data.get("ticket_id")}
