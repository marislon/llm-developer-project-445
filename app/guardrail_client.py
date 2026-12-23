"""Клиент guardrail-сервиса: verdikt вероятностный, решения — за кодом.

check(text, mode) → Verdict(safe, category, available):
  POST {GUARDRAIL_URL}/check {"text", "mode": "input"|"output"}.
Недоступность сервиса — НЕ исключение: Verdict(safe=True,
available=False) — чтение продолжается, действия блокируются флагом
guard_ok в политике (fail-closed). GuardState сессии — флаг хода,
который забирает политика через app.pep.
"""
from __future__ import annotations

from dataclasses import dataclass

try:
    import httpx2 as httpx
except ImportError:  # pragma: no cover
    import httpx

from core import config


@dataclass
class Verdict:
    """Вердикт guardrail: safe + категория; available=False — сервис молчит."""
    safe: bool = True
    category: str = ""
    available: bool = True


@dataclass
class GuardState:
    """Флаг guard_ok сессии: вход и выход прошли проверку, сервис жив.

    guard_ok=False → политика не пропускает Prepare/ConfirmCard/Execute.
    """
    input_ok: bool = True
    output_ok: bool = True
    degraded: bool = False

    @property
    def guard_ok(self) -> bool:
        return self.input_ok and self.output_ok and not self.degraded


async def check(text: str, mode: str = "input") -> Verdict:
    """Проверка текста; любой сбой сервиса — available=False, safe=True."""
    try:
        async with httpx.AsyncClient(trust_env=False, timeout=10) as client:
            r = await client.post(
                f"{config.GUARDRAIL_URL}/check",
                json={"text": text, "mode": mode},
            )
            r.raise_for_status()
            data = r.json()
        return Verdict(
            safe=data.get("verdict") == "safe",
            category=data.get("category", ""),
            available=True,
        )
    except Exception:  # noqa: BLE001 — недоступность не исключение: чтение живёт
        return Verdict(safe=True, category="", available=False)
