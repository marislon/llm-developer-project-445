"""PEP (точка принуждения): оркестратор спрашивает PDP, сам не решает.

Три запроса по пути карточки:
  prepare — подготовка: Deny → живой карточки не появляется;
  confirm — «да» абонента: Deny → до исполнения не доходит;
  execute — перед исполнением: Deny → исполнения нет.

Каждый вход несёт guard_ok — флаг guardrail-проверки текущего хода
(Verdict вероятностного фильтра, решение детерминированное — в политике).
Fail-closed: PDP недоступен → любой запрос закрыт с причиной
pdp_unavailable. Сессия PDP открывается лениво при первом запросе.
"""
from __future__ import annotations

import json
from dataclasses import dataclass

try:
    import httpx2 as httpx
except ImportError:  # pragma: no cover
    import httpx

from app import sessions as sessions_mod
from core import config

PDP_UNAVAILABLE = "pdp_unavailable"


@dataclass
class Decision:
    """Решение PDP: allowed + причина отказа."""
    allowed: bool
    reason: str = ""


class Pep:
    """Клиент PDP для сессии чата."""

    def __init__(self, session) -> None:
        self._session = session
        self._opened = False

    async def prepare(self, card) -> Decision:
        return await self._ask("Prepare", card)

    async def confirm(self, card) -> Decision:
        return await self._ask("ConfirmCard", card, path="/confirm")

    async def execute(self, card) -> Decision:
        return await self._ask("Execute", card)

    # ── внутреннее ───────────────────────────────────────────────────

    async def _ask(self, action: str, card, path: str = "/authorize") -> Decision:
        try:
            await self._ensure_session()
            body: dict = {"session_id": self._session.session_id, "input": self._input(card)}
            if path == "/authorize":
                body["action"] = action
            result = await self._post(path, body)
            return Decision(result.get("decision") == "Allow", result.get("reason", ""))
        except Exception:  # noqa: BLE001 — fail-closed: сбой PDP закрывает действие
            return Decision(False, PDP_UNAVAILABLE)

    async def _ensure_session(self) -> None:
        if self._opened:
            return
        al = sessions_mod.allowlist_of(self._session)
        await self._post("/session", {
            "session_id": self._session.session_id,
            "subject": {"sub": al.sub, "role": al.role, "scopes": al.scopes},
        })
        self._opened = True

    def _input(self, card) -> dict:
        al = sessions_mod.allowlist_of(self._session)
        return {
            "action": card.action,
            "pending_id": card.pending_id,
            "details": json.dumps(card.details, ensure_ascii=False),
            # флаг вероятностного guardrail: политика требует его в каждом permit
            "guard_ok": sessions_mod.guard_state_of(self._session).guard_ok,
            "sub": al.sub,
            "role": al.role,
            "scopes": al.scopes,
        }

    async def _post(self, path: str, payload: dict) -> dict:
        async with httpx.AsyncClient(trust_env=False, timeout=10) as client:
            r = await client.post(f"{config.PDP_URL}{path}", json=payload)
            r.raise_for_status()
            return r.json()
