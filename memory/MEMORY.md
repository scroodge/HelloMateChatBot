# HelloMate Project Memory

- [Основной язык — русский](feedback_russian_primary_language.md) — дефолт ru, шаблоны и UI на русском первично
- **Telegram Business** — основной режим: бот подключён к аккаунту владельца, готовит черновики ответов для личных чатов с контактами (Suggest Inbox), сам контактам не отправляет (`app/handlers/business.py`)
- **Deployment** — single-server Docker (SQLite, no Postgres), Mini App behind a reverse proxy with TLS. Infra specifics live in private agent memory, not this repo.
- **Reply debounce** — `REPLY_DEBOUNCE_SECONDS` (дефолт 5): ждёт паузу, склеивает короткие сообщения контакта, один ответ
- Документация: `README.md` (setup + env), `AGENTS.md` (инварианты и карта кода), `docs/agents/project-map.md` (точки входа и тесты), `docs/assistant/README.md` (личный ассистент)
