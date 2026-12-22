"""Сессии чата: identity, соединения с MCP, история планировщика.

Одна сессия = один пользователь чата. При открытии сессии backend —
доверенный клиент — выпускает у издателя токены для всех MCP-серверов
(по одному на resource, RFC 8707) и держит открытые соединения.

Claims токена определяют allowlist сессии (app.permissions) — два барьера
оркестратора строятся из него. pep_of(session) — отдаёт PEP сессии,
создавая его при первом обращении (шаги 5-6: сейчас заглушка, полноценный
клиент PDP приедет вместе с политиками).
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field

from core import config, db
from core.mcpclient import McpPool
from core.tokens import Tokens

from app import permissions


@dataclass
class PrepareDecision:
    """Решение PEP о подготовке карточки."""
    allowed: bool = True
    reason: str = ""


class _PepStub:
    """Минимальный PEP до шагов 5-6: карточка всегда допускается."""

    async def prepare(self, card) -> PrepareDecision:
        return PrepareDecision(True, "")


@dataclass
class Session:
    login: str
    user: config.User
    tokens: Tokens
    pool: McpPool
    thread: list = field(default_factory=list)   # история планировщика
    trace: list[str] = field(default_factory=list)
    trace_id: str = ""                           # сквозной id текущего хода
    planner: object | None = None                # собирается лениво на первом ходе
    pending_card: object | None = None           # живая карточка подтверждения
    pep: object | None = None                    # PEP сессии (лениво, шаги 5-6)
    claims: dict = field(default_factory=dict)   # claims токена (источник прав)
    allowlist: object | None = None              # Allowlist из claims (app.permissions)
    session_id: str = field(default_factory=lambda: f"sess_{uuid.uuid4().hex[:8]}")

    def note(self, tool: str) -> None:
        self.trace.append(tool)


SESSIONS: dict[str, Session] = {}


async def open_session(login: str) -> Session:
    user = config.USERS.get(login)
    if user is None:
        raise KeyError(f"неизвестный пользователь: {login}")

    tokens = Tokens(login)
    pool = McpPool(tokens, resource_keys=("crm", "billing", "kb", "actions"))
    await pool.connect()

    session = Session(login=login, user=user, tokens=tokens, pool=pool)
    # права сессии — из claims выпущенного токена, не из конфига
    session.claims = await tokens.claims("crm")
    session.allowlist = permissions.allowlist_from_claims(session.claims)
    db.execute(
        "insert into sessions(session_id, login, sub) values (%s, %s, %s)",
        (session.session_id, login, user.sub),
    )
    SESSIONS[session.session_id] = session
    return session


def get(session_id: str) -> Session | None:
    return SESSIONS.get(session_id)


def allowlist_of(session: Session):
    """Allowlist сессии; страховка для сессий, собранных не через open_session."""
    if session.allowlist is None:
        claims = session.claims or {
            "sub": session.user.sub,
            "role": session.user.role,
            "scope": " ".join(session.user.scopes),
        }
        session.allowlist = permissions.allowlist_from_claims(claims)
    return session.allowlist


def pep_of(session: Session):
    """PEP сессии: создаёт при первом обращении (оркестратор и smoke)."""
    if session.pep is None:
        session.pep = _PepStub()
    return session.pep
