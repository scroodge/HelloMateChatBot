# HelloMate task map

Verified against the source tree on 2026-09-26. Paths below are relative to the
repository root. Start with the row relevant to the task; this is not a mandate
to load every service. Shared constraints are in [AGENTS.md](../../AGENTS.md).

| Task | Entry points | Focused tests under `tests/` |
| --- | --- | --- |
| Contact discovery and approval | `app/services/contact_access.py`, `app/database/repositories/contacts.py`, `app/api/admin_routes.py`, `app/web/index.html` | `test_contact_access.py`, `test_admin_roster.py`, `test_migration_upgrade.py` |
| Contact delivery and debounce | `app/handlers/{business,messages,voice,incoming}.py`, `app/services/{settings,reply_debounce}_service.py` | `test_business_reply_mode.py`, `test_direct_reply_mode.py`, `test_reply_debounce_service.py` |
| Draft freshness and owner replies | `app/services/{draft,processing_status,suggestions}_service.py`, `app/handlers/{incoming,voice}.py`, `app/api/admin_routes.py` | `test_draft_freshness.py`, `test_processing_status_service.py`, `test_contact_access.py` |
| Gift advisor (owner-triggered analysis) | `app/services/gift_advisor_service.py`, `app/database/repositories/gift_analyses.py`, `app/api/admin_routes.py`, `app/web/index.html` | `test_gift_advisor_service.py`, `test_gift_advisor_api.py`, `test_migration_upgrade.py` |
| Reply policy and context | `app/services/reply_service.py`, `context_compiler.py`, `prompt_registry.py` | `test_reply_service.py`, `test_reply_sanitize.py`, `test_context_compiler.py`, `test_prompt_registry.py` |
| Owner learning | `app/services/{owner_reply_pairing,learning_proposals,style,examples}_service.py` | `test_owner_reply_pairing.py`, `test_learning_proposals.py`, `test_style_service.py`, `test_examples_service.py` |
| Facts and memory | `app/services/{contact_facts,summary,recall,rag}_service.py` | `test_contact_facts_service.py`, `test_summary_service.py`, `test_recall_service.py`, `test_rag_service.py` |
| Memory freshness and retries | `app/services/memory_health_service.py`, `app/database/repositories/memory_refresh.py`, `app/api/admin_routes.py`, `app/web/index.html` | `test_memory_health.py`, `test_migration_upgrade.py` |
| Owner assistant isolation | `app/handlers/assistant.py`, `app/services/assistant_service.py` | `test_assistant_service.py`, `test_direct_reply_mode.py` |
| Assistant tasks, heartbeat, memory | Design: `docs/assistant/{ARCHITECTURE,IMPLEMENTATION_SPEC,BACKLOG}.md`, ADR 0005; `app/services/assistant_*` (memory: `assistant_memory_{service,filter,rules}.py`), `app/jobs/assistant_jobs.py`, `app/handlers/{tasks,memory,status}.py` | `test_assistant_*.py`, `test_task_handlers.py`, `test_migration_upgrade.py`; offline gate `scripts/run_assistant_eval.py` |
| API and Mini App | `app/api/{main,admin_routes,routes,auth}.py`, `app/web/index.html` | `test_api_auth.py`, `test_admin_roster.py`, feature service tests |
| Storage | `app/database/{schema,db}.py`, `app/database/repositories/`, `alembic/versions/` | `test_migrations.py`, `test_repositories.py`, feature tests that exercise upgrades |
| Providers and jobs | `app/services/llm/`, `app/services/background_worker.py`, `app/api/main.py` | `test_llm_providers.py`, `test_background_worker.py` |
| Experiments and routing | `app/services/{candidate_evaluation,shadow_review,model_decision,fine_tuning_gate,reply_decision,risk_routing}_service.py` | corresponding `test_*_service.py` files, `test_evals.py` |
| Greeting settings and automatic delivery prevention | `app/main.py`, `app/jobs/greeting_jobs.py`, `app/handlers/incoming.py`, greeting services | `test_greeting_jobs.py`, `test_greeting_service.py`, `test_greeting_schedule.py`, `test_greeting_rules_service.py` |

## Current behavior versus historical documentation

- Contact settings support `suggest`/`off`; stored `auto` values resolve to drafts.
  Both Business and normal direct contact handlers use that policy. Owner assistant
  responses are a separate route. Older README examples still describe automatic sends.
- `ReplyDecisionService` can record an `auto` recommendation in shadow data. This
  is not an available contact setting or permission to send. Risk routing can only
  restrict configured behavior.
- The database engine and repositories are synchronous SQLAlchemy Core. Telegram
  and API run on different event loops/threads. Do not share loop-bound clients
  between their service graphs or replace storage with an async driver incidentally.
- API lifespan registers durable candidate-evaluation and shadow-review handlers;
  inspect individual memory services for their own scheduling behavior.
- Primary provider settings, optional fallback, and candidate credentials are
  separate concerns. Read `app/config.py`, provider factory and candidate service
  before changing one; an experiment does not promote itself to production.
- A fixture Eval run checks the harness and synthetic regression cases. It does
  not establish live model quality or validate an arbitrary prompt change alone.

## Analysis findings addressed by the agent documentation update

The previous AGENTS file lacked the application map; CLAUDE described auto-replies
and omitted the newer context, learning and experiment paths. The imported FastAPI
skill prescribed async database drivers and generic caching despite the current
synchronous repositories. The domain guide linked from CLAUDE did not exist.
Shared rules, this map and the scoped skills address those documentation gaps.
No application behavior or production deployment is changed by this update.
