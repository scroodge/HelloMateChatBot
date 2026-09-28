"""Typed, budgeted context for the personal assistant's replies (WI-1.2).

The assistant used to send its persona and the recent window and nothing else. This module
compiles the pieces the assistant should know, with the same deterministic compiler (budget,
deduplication, decisions) that contact replies use, and returns the *system messages* to put in
front of the conversation:

1. the persona, byte for byte, as its own message (a stable prefix that providers can cache);
2. one message with the volatile context: capability rules, the current local time and time
   zone, the owner's standing instructions, what is remembered about the owner, and the open
   tasks.

Directives (WI-3.7) and memories (WI-1.3) are inputs that stay empty until those items exist; an
empty block is simply omitted. The policy is versioned in ``prompt_registry`` so traces record it.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

from app.models.assistant_task import AssistantTask
from app.models.context import CompiledContext
from app.services.context_compiler import ContextCompiler, context_block
from app.services.prompt_registry import (
    ASSISTANT_CONTEXT_POLICY_VERSION,
    ASSISTANT_PROMPT_VERSION,
)

DEFAULT_TOKEN_BUDGET = 1500
MAX_LISTED_TASKS = 10
MAX_TASK_TITLE_CHARS = 120

# What the assistant can and cannot do. It answers in chat; reminders are created by the owner
# (or offered as a draft the owner confirms), so it must not promise to remind by itself.
CAPABILITY_RULES = (
    "Rules:\n"
    "- You can only reply in this chat. You cannot set reminders, change tasks or remember things "
    "by yourself while answering.\n"
    '- If the owner wants a reminder, tell them to write it like "напомни завтра в 9 позвонить '
    'маме" or use /task add. Never say you will remind them, and never claim an action you did '
    "not perform.\n"
    "- If the owner marked a task done or deleted it by mistake and wants it back, tell them to "
    "write /task reopen <id> (or tap the Undo button under that confirmation). You cannot do it "
    "for them.\n"
    '- A "Web search results" block below, if present, is what a search just found for this '
    "message; cite the linked source for anything you use from it. If that block is absent you "
    "have not searched the web this turn — never claim you looked something up online.\n"
    "- Use the facts below when they are relevant; do not invent facts about the owner."
)

_WHITESPACE = re.compile(r"\s+")


@dataclass(frozen=True, slots=True)
class AssistantContext:
    """Result of one compilation: the system messages and how they were chosen."""

    system_messages: tuple[dict[str, str], ...]
    compiled: CompiledContext
    prompt_version: str = ASSISTANT_PROMPT_VERSION
    context_policy_version: str = ASSISTANT_CONTEXT_POLICY_VERSION


def one_line(text: str, limit: int) -> str:
    """Collapse whitespace so user text can never add a line or a fake instruction block."""

    flat = _WHITESPACE.sub(" ", text).strip()
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def format_task(task: AssistantTask, zone: ZoneInfo, now: datetime) -> str:
    title = one_line(task.title, MAX_TASK_TITLE_CHARS)
    if task.due_at is None:
        return f"- #{task.id} (no due time): {title}"
    when = task.due_at.astimezone(zone).strftime("%a %d %b %H:%M")
    overdue = " (overdue)" if task.due_at < now else ""
    return f"- #{task.id} {when}{overdue}: {title}"


class AssistantContextCompiler:
    def __init__(
        self, *, token_budget: int = DEFAULT_TOKEN_BUDGET, max_tasks: int = MAX_LISTED_TASKS
    ) -> None:
        self._max_tasks = max_tasks
        self._compiler = ContextCompiler(token_budget=token_budget)

    def compile(
        self,
        *,
        persona: str,
        now: datetime,
        zone: ZoneInfo,
        open_tasks: Sequence[AssistantTask] = (),
        directives: Sequence[str] = (),
        memories: Sequence[str] = (),
        search_results: Sequence[str] = (),
        notes: Sequence[str] = (),
        live_messages: Sequence[dict[str, str]] = (),
    ) -> AssistantContext:
        local = now.astimezone(zone)
        blocks = [
            context_block(
                "persona",
                persona,
                priority=1000,
                placement="persona",
                required=True,
                source_id="assistant_profile",
            ),
            context_block("rules", CAPABILITY_RULES + "\n\n", priority=950, required=True),
            context_block(
                "time",
                f"Current local time: {local:%A, %d %B %Y, %H:%M} ({zone.key}).\n\n",
                priority=900,
                required=True,
            ),
            context_block(
                "directives",
                self._list("Standing instructions from the owner:", directives),
                priority=800,
            ),
            context_block(
                "search",
                self._list("Web search results:", search_results),
                priority=750,
                sensitivity="private",
            ),
            context_block(
                "memory",
                self._list("What you know about the owner:", memories),
                priority=700,
                sensitivity="private",
            ),
            context_block(
                "notes",
                self._list("Notes the owner saved with /remember:", notes),
                priority=650,
                sensitivity="private",
            ),
            context_block("tasks", self._tasks(open_tasks, zone, now), priority=600),
        ]
        compiled = self._compiler.compile(blocks)
        compiled = CompiledContext(
            system_prompt=compiled.system_prompt,
            blocks=compiled.blocks,
            estimated_tokens=compiled.estimated_tokens,
            live_messages=tuple(live_messages),
            reply_context=compiled.reply_context,
            decisions=compiled.decisions,
            considered_tokens=compiled.considered_tokens,
        )
        persona_text = "".join(b.content for b in compiled.blocks if b.placement == "persona")
        context_text = compiled.system_prompt.strip()
        messages = [{"role": "system", "content": persona_text}]
        if context_text:
            messages.append({"role": "system", "content": context_text})
        return AssistantContext(tuple(messages), compiled)

    @staticmethod
    def _list(header: str, items: Sequence[str]) -> str:
        lines = [f"- {one_line(item, 240)}" for item in items if item.strip()]
        return f"{header}\n" + "\n".join(lines) + "\n\n" if lines else ""

    def _tasks(self, tasks: Sequence[AssistantTask], zone: ZoneInfo, now: datetime) -> str:
        open_tasks = sorted(
            (t for t in tasks if t.status == "open"),
            key=lambda t: (t.due_at is None, t.due_at, t.id),
        )
        if not open_tasks:
            return ""
        shown = open_tasks[: self._max_tasks]
        lines = [format_task(task, zone, now) for task in shown]
        if len(open_tasks) > len(shown):
            lines.append(f"- … and {len(open_tasks) - len(shown)} more")
        return "The owner's open tasks:\n" + "\n".join(lines) + "\n\n"
