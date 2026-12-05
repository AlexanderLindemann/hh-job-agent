# HH Job Agent Guidelines

See [AGENTS.md](file:///Users/aleksandrlindemann/Desktop/hh-job-agent/AGENTS.md) and [docs/ARCHITECTURE.md](file:///Users/aleksandrlindemann/Desktop/hh-job-agent/docs/ARCHITECTURE.md) for full architecture and standards.

## Ключевые правила проекта:
1. **Используй скилл `architecture-map`** в начале и в конце каждой задачи (карта: `docs/ARCHITECTURE.md`). Не плоди дубликаты существующих сервисов.
2. **Запрещено использовать списки ключевых слов и подстрочный поиск** для классификации интентов сообщений (отказ, интервью, вопрос соискателю) — только через LLM.
3. **Все сообщения и переписки анализируются нейросетью** с получением структурированного JSON.
4. **Никаких шорткатов/эвристик перед вызовом нейросети**, искажающих реальный смысл сообщений работодателей.
