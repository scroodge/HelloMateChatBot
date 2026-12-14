"""HelloMate Telegram bot entrypoint."""

from __future__ import annotations

import logging
import threading

import uvicorn
from telegram import Update
from telegram.ext import (
    ApplicationBuilder,
    BusinessConnectionHandler,
    CallbackQueryHandler,
    CommandHandler,
    MessageHandler,
    TypeHandler,
    filters,
)

from app.api.main import create_api_app
from app.config import Config, ConfigError
from app.database.db import Database
from app.handlers.admin import (
    addgreeting_command,
    admin_help,
    delgreeting_command,
    getpersona_command,
    listgreetings_command,
    setgreeting_command,
    setgreetschedule_command,
    setgreettext_command,
    sethour_command,
    setlang_command,
    setpersona_command,
    setstarters_command,
    settings_command,
    togglegreeting_command,
    userinfo_command,
)
from app.handlers.assistant import assistant_command
from app.handlers.business import business_connection_handler, business_message_handler
from app.handlers.callbacks import callback_router
from app.handlers.commands import (
    about,
    dashboard_command,
    guard_contact_command,
    help_command,
    lang_command,
    profile_command,
    remember_command,
    setname_command,
    start,
)
from app.handlers.history import history_command
from app.handlers.memory import memory_command
from app.handlers.messages import private_text_message
from app.handlers.mood import mood_command, mood_history_command
from app.handlers.status import repair_command, status_command
from app.handlers.tasks import (
    cancel_command,
    note_owner_activity,
    pause_command,
    resume_command,
    task_command,
    tasks_command,
)
from app.handlers.voice import private_voice_message
from app.jobs.assistant_jobs import TelegramNotifier, register_assistant_jobs
from app.jobs.budget_jobs import register_budget_jobs
from app.services.assistant_actions import ActionExecutor
from app.services.assistant_context import AssistantContextCompiler
from app.services.assistant_data_service import AssistantDataService
from app.services.assistant_diagnostics import AssistantDiagnostics, ProviderInfo
from app.services.assistant_directive_service import AssistantDirectiveService
from app.services.assistant_heartbeat_service import AssistantHeartbeatService, RuleDecider
from app.services.assistant_history_service import AssistantHistoryService
from app.services.assistant_memory_filter import AssistantMemoryCapture, AssistantMemoryFilter
from app.services.assistant_memory_service import AssistantMemoryService
from app.services.assistant_pause_service import AssistantPauseService
from app.services.assistant_reembed_service import AssistantReembedService
from app.services.assistant_retention_service import AssistantRetentionService
from app.services.assistant_service import AssistantService
from app.services.assistant_settings import AssistantSettings, SystemClock
from app.services.assistant_task_capture import AssistantTaskCapture, TaskCaptureStore
from app.services.assistant_task_extractor import AssistantTaskExtractor
from app.services.assistant_task_service import AssistantTaskService
from app.services.budget_guard_service import BudgetGuardService
from app.services.business_service import BusinessService
from app.services.commitment_extractor import CommitmentExtractor
from app.services.contact_access import ContactAccess
from app.services.contact_facts_service import ContactFactsService
from app.services.draft_service import DraftService
from app.services.embedding_service import EmbeddingService
from app.services.event_service import EventService
from app.services.examples_service import ContactExamplesService
from app.services.fact_categories_service import FactCategoriesService
from app.services.greeting_rules_service import GreetingRulesService
from app.services.greeting_service import GreetingService
from app.services.learning_proposals_service import LearningProposalsService
from app.services.llm import LLMService
from app.services.llm.factory import build_fallback_llm_provider, build_llm_provider
from app.services.llm_model_settings import LlmModelSettings
from app.services.local_model_priority import LocalModelPriorityGate
from app.services.memory_service import MemoryService
from app.services.mood_service import MoodService
from app.services.owner_reply_pairing_service import OwnerReplyPairingService
from app.services.persona_service import PersonaService
from app.services.processing_status_service import ProcessingStatusService
from app.services.profile_service import ProfileService
from app.services.rag_service import RAGService
from app.services.recall_service import RecallService
from app.services.reply_debounce_service import ReplyDebounceService
from app.services.reply_decision_service import ReplyDecisionService
from app.services.reply_service import ReplyService
from app.services.risk_routing_service import RiskRoutingService
from app.services.settings_service import SettingsService
from app.services.style_service import StyleService
from app.services.suggestions_service import SuggestionsService
from app.services.memory_health_service import MemoryHealthService
from app.services.summary_service import SummaryService
from app.services.weather_service import WeatherService
from app.services.web_search_service import WebSearchService

logger = logging.getLogger(__name__)


def configure_logging(log_level: str) -> None:
    """Configure process logging."""

    logging.basicConfig(
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
        level=getattr(logging, log_level, logging.INFO),
    )
    # httpx logs the full request URL at INFO, which for Telegram includes the
    # bot token (…/bot<TOKEN>/getUpdates). Silence it to WARNING so the token
    # never lands in logs that might be shipped off the host.
    logging.getLogger("httpx").setLevel(logging.WARNING)


async def _close_llm_providers(application) -> None:
    """Close every provider's HTTP client on shutdown (the bot did not do this before)."""

    for provider in application.bot_data.get("llm_providers_to_close", []):
        close = getattr(provider, "aclose", None)
        if close is None:
            continue
        try:
            await close()
        except Exception:
            logging.getLogger(__name__).exception("Could not close an LLM provider cleanly")


def build_application(config: Config, database: Database, processing_status_service=None):
    """Build and configure the Telegram application."""

    contacts = ContactAccess(database.contacts, config.admin_user_ids)
    event_service = EventService(database.events)
    greeting_service = GreetingService(database.greetings, config.timezone)
    greeting_rules_service = GreetingRulesService(database.greeting_rules)
    processing_status_service = processing_status_service or ProcessingStatusService()
    suggestions_service = SuggestionsService(database.suggestions, database.feedback)
    drafts = DraftService(contacts, processing_status_service, suggestions_service)
    settings_service = SettingsService(
        database.settings,
        config.default_language,
        config.greeting_hour,
        drafts=drafts,
    )
    # The owner can switch the Ollama chat model in the Mini App; ``LLM_MODEL`` stays the fallback.
    llm_model_settings = LlmModelSettings(settings_service, config.llm_model)
    profile_service = ProfileService(database.profiles, config.timezone_name)
    mood_service = MoodService(database.moods)
    memory_service = MemoryService(database.memory, config.memory_window_size)
    llm_provider = build_llm_provider(config, model_resolver=llm_model_settings.current)
    fallback_llm_provider = build_fallback_llm_provider(config)
    # The assistant has its own provider group (ADR 0003): it may run on a different model, or
    # even a different provider, without touching what contacts use. When it is NOT explicitly
    # overridden, both groups resolve to the exact same backend, and a shared priority gate
    # (WI-2.4) makes sure a burst of assistant chatter never delays a contact's own reply.
    shares_backend = (
        config.assistant_llm_provider == config.llm_provider
        and config.assistant_llm_base_url == config.llm_base_url
        and config.assistant_llm_model == config.llm_model
    )
    priority_gate = LocalModelPriorityGate() if shares_backend else None
    llm_service = LLMService(
        llm_provider, database.feedback, fallback_llm_provider, priority_gate=priority_gate
    )
    assistant_llm_provider = build_llm_provider(
        config,
        "assistant",
        # Only when the assistant inherits the global group: an explicit ASSISTANT_LLM_* group
        # keeps its own model (ADR 0003).
        model_resolver=None if config.assistant_llm_explicit else llm_model_settings.current,
    )
    assistant_fallback_provider = build_fallback_llm_provider(config, "assistant")
    assistant_llm_service = LLMService(
        assistant_llm_provider,
        database.feedback,
        assistant_fallback_provider,
        priority_gate=priority_gate,
        is_assistant=True,
    )
    embedding_service = EmbeddingService(
        base_url=config.llm_base_url,
        model=config.llm_embedding_model,
        api_key=config.llm_api_key,
        provider=config.llm_provider,
    )
    rag_service = RAGService(
        database.documents,
        embedding_service,
        chunk_size=config.rag_chunk_size,
        top_k=config.rag_top_k,
    )
    weather_service = WeatherService(config.weather_city, config.timezone)
    persona_service = PersonaService(
        settings_service=settings_service,
        owner_name=config.owner_name,
        bot_name=config.bot_name,
    )
    business_service = BusinessService(database.business)
    reply_debounce_service = ReplyDebounceService(config.reply_debounce_seconds)
    reply_decision_service = ReplyDecisionService(
        database.reply_decisions, enabled=config.reply_decision_shadow_enabled
    )
    risk_routing_service = RiskRoutingService(
        settings_service, enabled=config.risk_routing_canary_enabled
    )
    memory_health_service = MemoryHealthService(database.memory_refresh)
    summary_service = SummaryService(
        memory_service=memory_service,
        llm_service=llm_service,
        settings_service=settings_service,
        window_size=config.memory_window_size,
        refresh_interval=config.summary_refresh_interval,
        max_chars=config.summary_max_chars,
        enabled=config.summary_enabled and config.ai_replies_enabled,
        health=memory_health_service,
    )
    fact_categories_service = FactCategoriesService(database.fact_categories)
    facts_service = ContactFactsService(
        repository=database.facts,
        memory_service=memory_service,
        llm_service=llm_service,
        settings_service=settings_service,
        refresh_interval=config.facts_refresh_interval,
        enabled=config.facts_enabled and config.ai_replies_enabled,
        categories_service=fact_categories_service,
        embedding_service=embedding_service,
        health=memory_health_service,
    )
    examples_service = ContactExamplesService(database.examples)
    learning_proposals_service = LearningProposalsService(
        database.learning_proposals, examples_service, facts_service
    )
    facts_service.on_protected = learning_proposals_service.propose_fact_correction_if_new
    owner_reply_pairing_service = OwnerReplyPairingService(
        database.owner_reply_pairs,
        suggestions_service,
        memory_service,
    )
    assistant_service = AssistantService(
        repository=database.assistant_profiles,
        memory_service=memory_service,
        llm_service=assistant_llm_service,
        settings_service=settings_service,
        enabled=config.ai_replies_enabled,
    )
    assistant_clock = SystemClock()
    assistant_settings = AssistantSettings(settings_service)
    assistant_task_service = AssistantTaskService(
        repository=database.assistant_tasks,
        settings=assistant_settings,
        profile_service=profile_service,
        clock=assistant_clock,
        runs=database.assistant_task_runs,
    )
    assistant_task_capture = AssistantTaskCapture(
        store=TaskCaptureStore(assistant_clock),
        tasks=assistant_task_service,
        settings=assistant_settings,
    )
    # WI-3.8: the bridge between the pillars. The contacts-pillar LLM group reads this text
    # already (it is that pillar's own conversation); no new provider exposure is introduced.
    learning_proposals_service.task_service = assistant_task_service
    commitment_extractor = CommitmentExtractor(llm_service)
    assistant_service.attach_context(
        AssistantContextCompiler(), assistant_task_service, assistant_clock
    )
    assistant_memory_service = AssistantMemoryService(
        repository=database.assistant_memories,
        embedding_service=embedding_service,
        settings=assistant_settings,
        clock=assistant_clock,
    )
    assistant_service.attach_memory(assistant_memory_service)
    assistant_memory_capture = AssistantMemoryCapture(
        memory=assistant_memory_service,
        memory_filter=AssistantMemoryFilter(assistant_llm_service),
        settings=assistant_settings,
    )
    assistant_history_service = AssistantHistoryService(
        memory_service=memory_service,
        embedding_service=embedding_service,
        top_k=config.recall_top_k,
        min_score=config.recall_min_score,
    )
    assistant_service.attach_history(assistant_history_service)
    assistant_web_search_service = WebSearchService(base_url=config.searxng_base_url)
    assistant_service.attach_search(assistant_web_search_service)
    assistant_directive_service = AssistantDirectiveService(
        repository=database.assistant_directives, clock=assistant_clock
    )
    assistant_service.attach_directives(assistant_directive_service)
    assistant_service.attach_notes(rag_service)
    assistant_data_service = AssistantDataService(
        assistant_service=assistant_service,
        task_service=assistant_task_service,
        memory_service_assistant=assistant_memory_service,
        conversation_memory_service=memory_service,
        directive_service=assistant_directive_service,
        action_log=database.assistant_action_log,
        task_runs=database.assistant_task_runs,
    )
    assistant_retention_service = AssistantRetentionService(
        action_log=database.assistant_action_log,
        settings_service=settings_service,
        clock=assistant_clock,
        task_runs=database.assistant_task_runs,
    )
    assistant_reembed_service = AssistantReembedService(
        memory_repository=memory_service.repository,
        assistant_memories_repository=database.assistant_memories,
        embedding_service=embedding_service,
        background_jobs=database.background_jobs,
        contacts=contacts,
    )
    recall_service = RecallService(
        memory_service=memory_service,
        embedding_service=embedding_service,
        window_size=config.memory_window_size,
        top_k=config.recall_top_k,
        min_chars=config.recall_min_chars,
        min_score=config.recall_min_score,
        backfill_batch=config.recall_backfill_batch,
        enabled=config.recall_enabled and config.ai_replies_enabled,
    )
    style_service = StyleService(
        memory_service=memory_service,
        llm_service=llm_service,
        settings_service=settings_service,
        refresh_interval=config.style_refresh_interval,
        max_chars=config.style_max_chars,
        enabled=config.style_enabled and config.ai_replies_enabled,
    )
    reply_service = ReplyService(
        llm_service=llm_service,
        memory_service=memory_service,
        mood_service=mood_service,
        profile_service=profile_service,
        settings_service=settings_service,
        rag_service=rag_service,
        weather_service=weather_service,
        facts_service=facts_service,
        recall_service=recall_service,
        examples_service=examples_service,
        learning_proposals_service=learning_proposals_service,
        context_token_budget=config.context_token_budget,
        enabled=config.ai_replies_enabled,
    )

    application = (
        ApplicationBuilder().token(config.bot_token).post_shutdown(_close_llm_providers).build()
    )
    assistant_notifier = TelegramNotifier(application)
    assistant_pause_service = AssistantPauseService(
        settings=assistant_settings,
        settings_service=settings_service,
        tasks=assistant_task_service,
        notifier=assistant_notifier,
        clock=assistant_clock,
    )
    assistant_executor = ActionExecutor(
        tasks=assistant_task_service,
        action_log=database.assistant_action_log,
        notifier=assistant_notifier,
        settings=assistant_settings,
        clock=assistant_clock,
        on_followup_sent=assistant_pause_service.on_followup_sent,
        weather_service=weather_service,
    )
    assistant_heartbeat_service = AssistantHeartbeatService(
        tasks=assistant_task_service,
        executor=assistant_executor,
        decider=RuleDecider(assistant_task_service),
        settings=assistant_settings,
        settings_service=settings_service,
        admin_user_ids=config.admin_user_ids,
        clock=assistant_clock,
    )
    application.bot_data["greeting_service"] = greeting_service
    application.bot_data["greeting_rules_service"] = greeting_rules_service
    application.bot_data["contact_access"] = contacts
    application.bot_data["draft_service"] = drafts
    application.bot_data["settings_service"] = settings_service
    application.bot_data["profile_service"] = profile_service
    application.bot_data["mood_service"] = mood_service
    application.bot_data["memory_service"] = memory_service
    application.bot_data["business_service"] = business_service
    application.bot_data["reply_debounce_service"] = reply_debounce_service
    application.bot_data["reply_decision_service"] = reply_decision_service
    application.bot_data["risk_routing_service"] = risk_routing_service
    application.bot_data["summary_service"] = summary_service
    application.bot_data["facts_service"] = facts_service
    application.bot_data["style_service"] = style_service
    application.bot_data["recall_service"] = recall_service
    application.bot_data["examples_service"] = examples_service
    application.bot_data["suggestions_service"] = suggestions_service
    application.bot_data["owner_reply_pairing_service"] = owner_reply_pairing_service
    application.bot_data["processing_status_service"] = processing_status_service
    application.bot_data["assistant_service"] = assistant_service
    application.bot_data["assistant_task_service"] = assistant_task_service
    application.bot_data["assistant_settings"] = assistant_settings
    application.bot_data["learning_proposals_service"] = learning_proposals_service
    application.bot_data["commitment_extractor"] = commitment_extractor
    application.bot_data["assistant_memory_capture"] = assistant_memory_capture
    application.bot_data["assistant_history_service"] = assistant_history_service
    application.bot_data["assistant_web_search_service"] = assistant_web_search_service
    application.bot_data["assistant_directive_service"] = assistant_directive_service
    application.bot_data["assistant_data_service"] = assistant_data_service
    application.bot_data["assistant_retention_service"] = assistant_retention_service
    application.bot_data["assistant_reembed_service"] = assistant_reembed_service
    application.bot_data["assistant_task_capture"] = assistant_task_capture
    application.bot_data["assistant_heartbeat_service"] = assistant_heartbeat_service
    application.bot_data["assistant_pause_service"] = assistant_pause_service
    budget_guard_service = BudgetGuardService(
        feedback_repository=database.feedback,
        settings_service=settings_service,
        clock=assistant_clock,
    )
    application.bot_data["budget_guard_service"] = budget_guard_service

    def _register_jobs() -> None:
        register_assistant_jobs(application)
        register_budget_jobs(application)

    application.bot_data["assistant_diagnostics"] = AssistantDiagnostics(
        database=database,
        providers=[
            ProviderInfo(
                "contacts",
                llm_provider,
                config.llm_provider,
                config.llm_model,
                model_resolver=llm_model_settings.current,
            ),
            ProviderInfo(
                "assistant",
                assistant_llm_provider,
                config.assistant_llm_provider,
                config.assistant_llm_model,
                separate=config.assistant_llm_explicit,
                model_resolver=(
                    None if config.assistant_llm_explicit else llm_model_settings.current
                ),
            ),
        ],
        embedding_model=config.llm_embedding_model,
        memory_service=memory_service,
        tasks=assistant_task_service,
        settings=assistant_settings,
        settings_service=settings_service,
        capture=assistant_task_capture,
        expected_jobs=("assistant_heartbeat", "assistant_retention", "budget_check"),
        job_queue=lambda: application.job_queue,
        register_jobs=_register_jobs,
        clock=assistant_clock,
        budget_guard=budget_guard_service,
    )
    application.bot_data["assistant_task_extractor"] = AssistantTaskExtractor(assistant_llm_service)
    application.bot_data["reply_service"] = reply_service
    application.bot_data["persona_service"] = persona_service
    application.bot_data["event_service"] = event_service
    application.bot_data["rag_service"] = rag_service
    application.bot_data["llm_provider"] = llm_provider
    application.bot_data["llm_model_settings"] = llm_model_settings
    application.bot_data["llm_providers_to_close"] = [
        provider
        for provider in (
            llm_provider,
            fallback_llm_provider,
            assistant_llm_provider,
            assistant_fallback_provider,
        )
        if provider is not None
    ]
    application.bot_data["admin_user_ids"] = config.admin_user_ids
    application.bot_data["default_language"] = config.default_language
    application.bot_data["mini_app_url"] = config.mini_app_url
    application.bot_data["mini_app_dev"] = config.mini_app_dev
    application.bot_data["api_port"] = config.api_port
    application.bot_data["business_mode_enabled"] = config.business_mode_enabled

    private_chat = filters.ChatType.PRIVATE & filters.UpdateType.MESSAGE
    # Any update from the owner proves the bot is not blocked: clear the flag (group -1 runs first
    # and does not stop the other handlers).
    application.add_handler(TypeHandler(Update, note_owner_activity), group=-1)
    application.add_handler(
        MessageHandler(private_chat & filters.COMMAND, guard_contact_command), group=-2
    )
    application.add_handler(CommandHandler("start", start, filters=private_chat))
    application.add_handler(CommandHandler("help", help_command, filters=private_chat))
    application.add_handler(CommandHandler("about", about, filters=private_chat))
    application.add_handler(CommandHandler("lang", lang_command, filters=private_chat))
    application.add_handler(CommandHandler("profile", profile_command, filters=private_chat))
    application.add_handler(CommandHandler("setname", setname_command, filters=private_chat))
    application.add_handler(CommandHandler("mood", mood_command, filters=private_chat))
    application.add_handler(
        CommandHandler("moodhistory", mood_history_command, filters=private_chat)
    )
    application.add_handler(CommandHandler("remember", remember_command, filters=private_chat))
    application.add_handler(CommandHandler("dashboard", dashboard_command, filters=private_chat))
    application.add_handler(CommandHandler("admin", admin_help, filters=private_chat))
    application.add_handler(CommandHandler("settings", settings_command, filters=private_chat))
    application.add_handler(CommandHandler("setlang", setlang_command, filters=private_chat))
    application.add_handler(
        CommandHandler("setgreeting", setgreeting_command, filters=private_chat)
    )
    application.add_handler(
        CommandHandler("setgreettext", setgreettext_command, filters=private_chat)
    )
    application.add_handler(
        CommandHandler("setgreetschedule", setgreetschedule_command, filters=private_chat)
    )
    application.add_handler(
        CommandHandler("greetings", listgreetings_command, filters=private_chat)
    )
    application.add_handler(
        CommandHandler("addgreeting", addgreeting_command, filters=private_chat)
    )
    application.add_handler(
        CommandHandler("delgreeting", delgreeting_command, filters=private_chat)
    )
    application.add_handler(
        CommandHandler("togglegreeting", togglegreeting_command, filters=private_chat)
    )
    application.add_handler(
        CommandHandler("setstarters", setstarters_command, filters=private_chat)
    )
    application.add_handler(CommandHandler("sethour", sethour_command, filters=private_chat))
    application.add_handler(CommandHandler("setpersona", setpersona_command, filters=private_chat))
    application.add_handler(CommandHandler("getpersona", getpersona_command, filters=private_chat))
    application.add_handler(CommandHandler("userinfo", userinfo_command, filters=private_chat))
    application.add_handler(CommandHandler("assistant", assistant_command, filters=private_chat))
    application.add_handler(CommandHandler("task", task_command, filters=private_chat))
    application.add_handler(CommandHandler("tasks", tasks_command, filters=private_chat))
    application.add_handler(CommandHandler("cancel", cancel_command, filters=private_chat))
    application.add_handler(CommandHandler("pause", pause_command, filters=private_chat))
    application.add_handler(CommandHandler("memory", memory_command, filters=private_chat))
    application.add_handler(CommandHandler("history", history_command, filters=private_chat))
    application.add_handler(CommandHandler("status", status_command, filters=private_chat))
    application.add_handler(CommandHandler("repair", repair_command, filters=private_chat))
    application.add_handler(CommandHandler("resume", resume_command, filters=private_chat))
    application.add_handler(CallbackQueryHandler(callback_router))
    if config.business_mode_enabled:
        application.add_handler(BusinessConnectionHandler(business_connection_handler))
        application.add_handler(
            MessageHandler(filters.UpdateType.BUSINESS_MESSAGE, business_message_handler)
        )
    application.add_handler(
        MessageHandler(private_chat & filters.TEXT & ~filters.COMMAND, private_text_message)
    )
    application.add_handler(MessageHandler(private_chat & filters.VOICE, private_voice_message))

    register_assistant_jobs(application)
    register_budget_jobs(application)
    return application


def _start_api_server(
    config: Config, database: Database, processing_status_service=None
) -> threading.Thread:
    api_app = create_api_app(config, database, processing_status_service)
    thread = threading.Thread(
        target=uvicorn.run,
        kwargs={
            "app": api_app,
            "host": config.api_host,
            "port": config.api_port,
            "log_level": config.log_level.lower(),
        },
        daemon=True,
    )
    thread.start()
    return thread


def main() -> None:
    """Run HelloMate with long polling and optional API server."""

    try:
        config = Config.from_env()
    except ConfigError as exc:
        raise SystemExit(str(exc)) from exc

    configure_logging(config.log_level)
    logger.info("Starting HelloMate bot")

    with Database(config.database_url) as database:
        processing_status_service = ProcessingStatusService()
        if config.mini_app_url or config.mini_app_dev:
            _start_api_server(config, database, processing_status_service)
            logger.info("API server started on %s:%s", config.api_host, config.api_port)
            if config.mini_app_dev:
                logger.warning(
                    "MINI_APP_DEV is enabled — open http://127.0.0.1:%s in a browser",
                    config.api_port,
                )

        application = build_application(config, database, processing_status_service)
        allowed_updates = ["message", "callback_query"]
        if config.business_mode_enabled:
            allowed_updates.extend(
                ["business_connection", "business_message", "edited_business_message"]
            )
        application.run_polling(allowed_updates=allowed_updates)


if __name__ == "__main__":
    main()
