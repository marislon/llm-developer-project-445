"""Контракты действий action-MCP (шаг 3).

Три класса исходов действия:
- ошибка валидации -> машиночитаемая подсказка, модель исправляет вызов;
- бизнес-правило (код в BUSINESS_RULE_CODES) -> повторять бессмысленно,
  модель пересказывает отказ абоненту;
- сбой инфраструктуры -> прячется за одним повтором в core/mcpclient.py.
"""

from __future__ import annotations

import re

# Коды, при которых повторять вызов бессмысленно.
BUSINESS_RULE_CODES = frozenset({
    "same_tariff",
    "tariff_not_available",
    "service_already_on",
    "service_already_off",
})


class ActionError(Exception):
    """Ошибка действия с машиночитаемым кодом и подсказками для модели."""

    def __init__(self, code: str, message: str, hints: dict | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.hints = hints or {}

    def to_payload(self) -> dict:
        payload = {"error": self.code, "message": self.message}
        payload.update(self.hints)
        return payload


def _fold(name: str) -> str:
    """Нижний регистр, ё->е, убраны кавычки/лишние пробелы."""
    return " ".join(
        name.lower().replace("ё", "е").replace('"', "").replace("'", "").split()
    )


def normalize_tariff(name: str, available: list[str]) -> str:
    """Название тарифа как его расслышала модель -> точное название из справочника."""
    wanted = _fold(name)
    for tariff in available:
        if _fold(tariff) == wanted:
            return tariff
    raise ActionError(
        "unknown_tariff",
        f"Неизвестный тариф: {name!r}",
        {"available": available},
    )


def normalize_service(name: str, available: list[str]) -> str:
    wanted = _fold(name)
    for service in available:
        if _fold(service) == wanted:
            return service
    raise ActionError(
        "unknown_service",
        f"Неизвестная услуга: {name!r}",
        {"available": available},
    )


def normalize_phone(phone: str) -> str:
    digits = re.sub(r"\D", "", phone or "")
    if len(digits) == 11 and digits.startswith("8"):
        digits = "7" + digits[1:]
    elif len(digits) == 10:
        digits = "7" + digits
    if len(digits) != 11 or not digits.startswith("7"):
        raise ActionError(
            "invalid_phone",
            f"Некорректный номер телефона: {phone!r}",
            {"expected_format": "+7XXXXXXXXXX"},
        )
    return "+" + digits


def normalize_email(email: str) -> str:
    value = (email or "").strip().lower()
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", value):
        raise ActionError(
            "invalid_email",
            f"Некорректный e-mail: {email!r}",
            {"expected_format": "user@example.com"},
        )
    return value
