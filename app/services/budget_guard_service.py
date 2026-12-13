"""Per-pillar cloud LLM budget guard and usage view (WI-2.3).

Every generation is already logged to ``generation_runs`` with token counts, provider and
purpose (Phase 19's tracing). This turns that log into two things: a monthly usage summary per
pillar (``contacts`` vs ``assistant``), surfaced in ``/status``, and a non-blocking notice sent
once per month to the owner when a configured token budget is crossed.

Local models (Ollama) cost nothing per token, so only cloud providers (``openai``,
``anthropic``) count toward the budget; a local-only deployment (today's production) always
reads as 0 used, no configured cap. A pillar's purpose strings all start with "assistant"
(``assistant``, ``assistant_memory_filter``, ``assistant_task_parse``); everything else is the
contacts pillar (``draft``, ``facts``, ``gift``, ``preview``, ``reply``, ``style``, ``summary``).

Deliberately non-blocking: a miscalibrated cap must never silently stop the bot from replying.
If a hard stop is wanted later, this is the seam to add it at.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from app.services.assistant_settings import Clock, SystemClock
from app.services.settings_service import SettingsService

CLOUD_PROVIDERS = frozenset({"openai", "anthropic"})
PILLARS = ("contacts", "assistant")

BUDGET_SETTING = {
    "contacts": "contacts_monthly_token_budget",
    "assistant": "assistant_monthly_token_budget",
}
NOTIFIED_SETTING = {
    "contacts": "contacts_budget_notified_month",
    "assistant": "assistant_budget_notified_month",
}


def pillar_of(purpose: str) -> str:
    return "assistant" if purpose.startswith("assistant") else "contacts"


@dataclass(frozen=True, slots=True)
class PillarUsage:
    pillar: str
    cloud_input_tokens: int
    cloud_output_tokens: int
    cloud_calls: int
    budget_tokens: int | None  # None = no cap configured for this pillar
    over_budget: bool

    @property
    def total_tokens(self) -> int:
        return self.cloud_input_tokens + self.cloud_output_tokens


class BudgetGuardService:
    def __init__(
        self,
        *,
        feedback_repository: Any,
        settings_service: SettingsService,
        clock: Clock | None = None,
    ) -> None:
        self.feedback_repository = feedback_repository
        self.settings_service = settings_service
        self.clock = clock or SystemClock()

    def _month_start(self) -> datetime:
        now = self.clock.now()
        return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)

    def _month_key(self) -> str:
        return self._month_start().strftime("%Y-%m")

    def _budget_tokens(self, pillar: str) -> int | None:
        raw = self.settings_service.get_bot_setting(BUDGET_SETTING[pillar], "")
        if not raw:
            return None
        try:
            value = int(raw)
        except ValueError:
            return None
        return value if value > 0 else None

    def usage_this_month(self, pillar: str) -> PillarUsage:
        """Cloud-only token usage for ``pillar`` since the start of the current month."""

        rows = self.feedback_repository.usage_since(self._month_start())
        input_tokens = output_tokens = calls = 0
        for row in rows:
            if pillar_of(row["purpose"]) != pillar:
                continue
            if row["provider"] not in CLOUD_PROVIDERS:
                continue
            input_tokens += row["input_tokens"] or 0
            output_tokens += row["output_tokens"] or 0
            calls += row["calls"] or 0
        budget = self._budget_tokens(pillar)
        over_budget = budget is not None and (input_tokens + output_tokens) >= budget
        return PillarUsage(
            pillar=pillar,
            cloud_input_tokens=input_tokens,
            cloud_output_tokens=output_tokens,
            cloud_calls=calls,
            budget_tokens=budget,
            over_budget=over_budget,
        )

    def usage_summary(self) -> dict[str, PillarUsage]:
        return {pillar: self.usage_this_month(pillar) for pillar in PILLARS}

    def check_and_get_first_crossing(self, pillar: str) -> PillarUsage | None:
        """Usage if ``pillar`` is over budget and this is the first check of it this month.

        Marks the month as notified either way it is over budget, so a caller wiring an owner
        notification (see ``app/jobs/budget_jobs.py``) sends it exactly once per crossing.
        """
        usage = self.usage_this_month(pillar)
        if not usage.over_budget:
            return None
        month_key = self._month_key()
        already_notified = self.settings_service.get_bot_setting(NOTIFIED_SETTING[pillar], "")
        if already_notified == month_key:
            return None
        self.settings_service.set_bot_setting(NOTIFIED_SETTING[pillar], month_key)
        return usage
