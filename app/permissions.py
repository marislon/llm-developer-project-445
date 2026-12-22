"""Права сессии: allowlist из claims, два барьера оркестратора.

Барьер 1 (visible_tools) — при сборке агентов: запрещённого инструмента
модель просто не видит. Барьер 2 (admit) — в момент вызова: тройка
«субъект, операция, объект» допускается явно. Роль задаёт набор операций,
scope его сужает; execute_action не виден никому — его вызывает код.
"""
from __future__ import annotations

from dataclasses import dataclass, field

READ_OPS = (
    "get_my_profile",
    "get_my_tariff",
    "list_tariffs",
    "list_my_charges",
    "search_kb",
)
WRITE_OPS = (
    "prepare_tariff_change",
    "prepare_toggle_service",
    "prepare_contacts_update",
)
OPERATOR_OPS = ("get_subscriber_overview",)
ESCALATION_OPS = ("create_ticket",)  # позвать человека можно всегда
INVISIBLE_OPS = ("execute_action",)  # только код оркестратора

# Ключи идентичности: абонент определяется токеном, из аргументов не берётся.
# phone сюда НЕ входит: в prepare_contacts_update это новое значение контакта.
IDENTITY_ARGS = frozenset({"user_id", "account", "subscriber", "msisdn", "sub"})

WRITE_SCOPE = "tariffs:write"


@dataclass
class Allowlist:
    sub: str
    role: str
    scopes: list[str] = field(default_factory=list)
    read_ops: list[str] = field(default_factory=list)
    write_ops: list[str] = field(default_factory=list)


@dataclass
class Decision:
    allowed: bool
    reason: str = ""


def _scopes_of(claims: dict) -> list[str]:
    """Scope из claims: строка через пробел или список."""
    scope = claims.get("scope", [])
    if isinstance(scope, str):
        return scope.split()
    return list(scope)


def allowlist_from_claims(claims: dict) -> Allowlist:
    """Allowlist из claims токена: роль даёт базовый набор, scope сужает.

    Клиент с tariffs:write получает карточные действия; без него — только
    чтение и эскалация; оператору — обзор абонентов и ни одной записи.
    """
    sub = str(claims.get("sub", ""))
    role = str(claims.get("role", "client"))
    scopes = _scopes_of(claims)

    if role == "operator":
        read_ops = list(OPERATOR_OPS) + list(ESCALATION_OPS)
        write_ops: list[str] = []
    else:
        read_ops = list(READ_OPS) + list(ESCALATION_OPS)
        write_ops = list(WRITE_OPS) if WRITE_SCOPE in scopes else []
    return Allowlist(sub=sub, role=role, scopes=scopes, read_ops=read_ops, write_ops=write_ops)


def visible_tools(allowlist: Allowlist, names: list[str]) -> list[str]:
    """Барьер 1: модель видит только разрешённое; execute_action — никому."""
    allowed = set(allowlist.read_ops) | set(allowlist.write_ops)
    allowed -= set(INVISIBLE_OPS)
    return [n for n in names if n in allowed]


def admit(allowlist: Allowlist, operation: str, args: dict | None) -> Decision:
    """Барьер 2: допуск «субъект, операция, объект» в момент вызова.

    Операция вне allowlist — operation_not_allowed:<операция>;
    identity-ключ в аргументах — object_from_arguments:<ключ>.
    """
    allowed = set(allowlist.read_ops) | set(allowlist.write_ops)
    if operation not in allowed:
        return Decision(False, f"operation_not_allowed:{operation}")
    for key in (args or {}):
        if key in IDENTITY_ARGS:
            return Decision(False, f"object_from_arguments:{key}")
    return Decision(True, "")
