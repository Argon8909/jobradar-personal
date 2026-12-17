# Dialogue — безопасность действий и первый поиск

## Why

Аудит `d6b741732ec2339563f2c43c3e119a1262d2025d` обнаружил перенос разрешения между контекстами (D-02), обход подтверждения сброса (D-03) и запуск без выяснения условий (D-04). Основа корректировки — ревью `461a363fd37cb1c7c8f4523a38b4adb57b4b505b` в ветке `jobradar-v0.2.1-openspec` и опубликованные решения владельца R-01–R-13. Статус — проект для повторного независимого ревью. Реализация требует отдельного поручения после ревью.

## What Changes

- D-02. Сервер проверяет полный план до исполнения. Менять критерии можно только в активном контексте. Переход допустим отдельно или последним шагом и завершает цикл. Любое действие после перехода делает всё поручение недопустимым. При техническом сбое сообщаем результат каждого шага и прекращаем выполнение.
- D-03. Удаление всех действующих критериев, включая последний, требует предпросмотра и отдельного согласия на любом пути записи. При явном частичном удалении с сохранением хотя бы одного критерия дополнительный вопрос не нужен.
- D-04. Проверяем готовность условий перед поиском. До первого фактического начала исполнения в каждом контексте нужны сводка и одноразовое согласие. Резервирование само по себе не считается началом. После доказанного старта последующие прямые поручения обходятся без повторного согласия, в том числе после повторного выяснения условий при сбросе.

## Capabilities

### New Capabilities

- `dialogue-action-authorization` — полномочия, порядок и изоляция. FR-004, FR-026, FR-033–FR-035, BR-005, BR-010, BR-014.
- `dialogue-context-reset` — защита по последствиям. FR-043 в границах v0.2, FR-035, BR-010, BR-014.
- `dialogue-first-search` — готовность, согласие и факт старта. FR-002, FR-005–FR-007, FR-024, BR-009, BR-010, BR-013.

### Modified Capabilities

В базовом каталоге OpenSpec пока нет соответствующих specs. Три дельты впервые описывают существующую функциональность.

## Impact

Затронуты Dialogue, Orchestrator, Dispatcher, профили, контексты, резервирование и исполнитель Search, хранение состояния в SQLite, инструкции модели и будущие регрессионные проверки. Сохраняем права и совместимые входы 11 команд и расширений FR-043 в пределах новых правил. Для всех путей действует NFR-OPS-005. FR-034 проверяем на регрессию. Сохраняем профили, контексты, историю, задачи, вакансии, карточки и оценки.

За пределами работы остаются D-01, D-05–D-11, другие части FR-043, алгоритмы HH/LLM, панель прогресса и смена СУБД. Общую историю не перерабатываем. Здесь меняются только граница переключения и подтверждения D-02–D-04.

## Источники и редакции

Опубликованные редакции для этого change перечислены в `docs/reference/sources.json` по ключу `changes`. Ссылки ведут на страницы Confluence. Соответствие решениям и сценариям приведено в design.md. Дополнительная регрессия — `docs/backlog/prompt-behavior.md`.

- [OpenSpec — Dialogue](https://arkadijgoncarov.atlassian.net/wiki/spaces/JOBRADAR/pages/7766080) — редакция 2.
- [Реестр функциональных требований MVP JobRadar — FR-001–FR-047](https://arkadijgoncarov.atlassian.net/wiki/spaces/JOBRADAR/pages/1572885) — редакция 22.
- [Бизнес-правила поиска (Product Discovery)](https://arkadijgoncarov.atlassian.net/wiki/spaces/JOBRADAR/pages/1179665) — редакция 10.
- [FR-043 — CRUD профилей и поисковых контекстов через диалог](https://arkadijgoncarov.atlassian.net/wiki/spaces/JOBRADAR/pages/5963804) — редакция 4.
- [Tool Calling — реестр команд v0.1 и правила доступа](https://arkadijgoncarov.atlassian.net/wiki/spaces/JOBRADAR/pages/2359317) — редакция 9.
- [Architecture — Tool Calling и контуры LLM](https://arkadijgoncarov.atlassian.net/wiki/spaces/JOBRADAR/pages/2457601) — редакция 4.
- [Состав и ограничения v0.2 — поисковый алгоритм и фоновая обработка](https://arkadijgoncarov.atlassian.net/wiki/spaces/JOBRADAR/pages/4620289) — редакция 13.
- [Tool Calling — полные JSON Schema 11 команд](https://arkadijgoncarov.atlassian.net/wiki/spaces/JOBRADAR/pages/2490371) — редакция 1.
- [Database — сообщения и поисковые задачи](https://arkadijgoncarov.atlassian.net/wiki/spaces/JOBRADAR/pages/1802256) — редакция 4.
- [NFR — Логирование, наблюдаемость и интеграция с DevOps-агентом](https://arkadijgoncarov.atlassian.net/wiki/spaces/JOBRADAR/pages/1605636) — редакция 5.
- [Регламент разработки JobRadar — Spec-Driven Development (SDD)](https://arkadijgoncarov.atlassian.net/wiki/spaces/JOBRADAR/pages/6946818) — редакция 1.
- [Регламент аудита, тестирования и приёмки JobRadar](https://arkadijgoncarov.atlassian.net/wiki/spaces/JOBRADAR/pages/6946870) — редакция 1.
- [OpenSpec — регламент разработки](https://arkadijgoncarov.atlassian.net/wiki/spaces/JOBRADAR/pages/7667736) — редакция 2.
