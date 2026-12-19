"""Планировщик: план запусков доменных агентов до всякого исполнения.

План — структурированный выход LLM, но исполнению он не принадлежит:
гейт оркестратора оставляет только шаги известных агентов и снимает
пометку action у read-агентов. Действия идут через карточку подтверждения.
"""
from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from app import llm

READ_AGENTS = ("data", "kb")
ACTION_AGENTS = ("tariff", "tickets")


class Step(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    agent: str = Field(alias="agentName")
    task: str = Field(alias="job")
    why: str = ""
    action: bool = False


class Plan(BaseModel):
    steps: list[Step] = []
    question: str | None = None


PLANNER_PROMPT = """Ты планировщик ассистента мобильного оператора. Составляешь план из шагов для доменных агентов; исполнением управляет код.

Каталог агентов:
- data — данные абонента: профиль, тариф, каталог тарифов, списания.
- kb — база знаний: правила оператора, условия, последствия.
- tariff — изменения абонента: смена тарифа, подключение/отключение услуг, обновление контактов. Исполнения у него нет: он готовит изменение (prepare) и просит подтверждение абонента.
- tickets — эскалация: обращение оператору поддержки.

Правила планирования:
- Вопрос о данных абонента (тариф, баланс, списания, услуги) — один шаг data.
- Вопрос о правилах и последствиях — один шаг kb.
- «Почему списание» — два шага: data, затем kb.
- Изменения (смена тарифа, услуги, контакты) — агент tariff с action=true.
- Вне тем оператора (жалоба, просьба оператора, эскалация) — агент tickets с action=true.
- Названия тарифов пиши строчными буквами, без кавычек.
- Если данных для плана мало — верни уточняющий вопрос в question, шаги оставь пустым списком.

Каждый шаг: agentName (имя агента из каталога), job (что узнать или сделать), why (зачем), action (true — шаг меняет данные)."""


def build_planner() -> Agent:
    return llm.build_agent("planner", PLANNER_PROMPT, output_type=Plan)


def gate(plan: Plan, known: tuple[str, ...] = READ_AGENTS + ACTION_AGENTS) -> tuple[list[Step], list[str]]:
    """Гейт: неизвестные агенты отброшены; пометка action остаётся
    только у action-агентов (tariff, tickets), у read-агентов снята."""
    kept: list[Step] = []
    dropped: list[str] = []
    for step in plan.steps:
        if step.agent not in known:
            dropped.append(f"gate: неизвестный агент '{step.agent}' — шаг отброшен")
            continue
        if step.agent in READ_AGENTS and step.action:
            dropped.append(f"gate: у агента чтения '{step.agent}' снята пометка action")
            step.action = False
        kept.append(step)
    return kept, dropped


async def next_plan(planner_agent, history: list, message: str) -> tuple[Plan, list]:
    """Один вызов планировщика по истории диалога → (Plan, история хода)."""
    from agents import Runner

    items = list(history) + [{"role": "user", "content": message}]
    result = await Runner.run(planner_agent, items)
    try:
        plan = result.final_output_as(Plan)
    except Exception:  # noqa: BLE001 — кривой JSON модели становится вопросом
        plan = Plan(question=str(result.final_output))
    return plan, items
