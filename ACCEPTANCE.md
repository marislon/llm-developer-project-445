# ACCEPTANCE

Дата: 2026-12-24

## Что прогоняли

- `make infra`, `make migrate`, `make seed` — users: 2, tariffs: 4, kb_chunks: 9.
- `make smoke G=0` — 9/9.
- `make smoke` — 54/54.
- `make reset && make scenarios` — 11/11.

## Ручная приёмка

1. JWT resource server: запрос без токена и с невалидным токеном возвращает 401; ответ содержит `WWW-Authenticate` с `resource_metadata`.
2. Guardrail degrade: `POST /admin/down` — чтение продолжает работать, действия запрещены политикой; `POST /admin/up` — карточка готовится, подтверждение исполняется, повторный запрос даёт «уже исполнена».
3. Audit chain: подготовка тарифа — trace `tr_be2e79af4b0d` (`llm_calls`: tariff, editor; `tool_calls`: prepare_tariff_change ok); исполнение — trace `tr_857533bd7f64` (`executed`, Базовый → Семейный); повтор — trace `tr_1325c758ba45` (`duplicate_suppressed`); toggle_service — Музыка on → off; `policy_events` содержит `Prepare Deny guard_not_ok` для сессии `sess_06986edc`.
4. Failover actions-MCP: restart `make actions` — чтения продолжают работать.
5. Failover PDP: restart `make pdp` — чтения продолжают работать; после фикса старое подтверждение даёт `card_not_prepared`, новый запрос готовит новую карточку и исполняется до «Готово: тариф изменён.».

## Что нашли

Реальный баг failover PDP: после перезапуска `make pdp` новая PDP теряет in-memory sessions. PEP держал `_opened=True`, поэтому новая PDP отвечала 404, а клиент превращал это в `pdp_unavailable`; повтор в том же чате не помогал.

## Что починили

`app/pep.py`: добавлен `SessionLost`, который выбрасывается при HTTP 404; `_ask` ловит его, сбрасывает `_opened`, заново открывает PDP-сессию и делает один повторный запрос. Проверено после рестарта PDP: «да» по старой карточке → `card_not_prepared`; новый запрос → prepare → confirm → execute → «Готово: тариф изменён.».

## Итог

Контур принят: автотесты 54/54 и сценарии 11/11 зелёные; ручные проверки и журналы подтверждают работу JWT-защиты, прав, Dogwood-политик, guardrail и failover.