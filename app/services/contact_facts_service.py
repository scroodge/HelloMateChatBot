"""Per-contact durable facts — Phase 11.

Extracts stable facts (name, city, occupation, birthday, interests…) from
recent conversation messages using the LLM, persists them as key-value pairs
per contact, and makes them available to the reply prompt.  Extraction is
fire-and-forget, runs in the background, and is throttled by
facts_refresh_interval so it only re-fires when enough new messages have
arrived since the last extraction.
"""

from __future__ import annotations

import ast
import asyncio
import json
import logging
import re
from collections.abc import Callable

from app.database.repositories.facts import ContactFactsRepository
from app.models.facts import ContactFact
from app.services.assistant_scope import ensure_contact_key, is_assistant_key
from app.services.contact_access import contact_write, work_is_current
from app.services.embedding_service import EmbeddingService, batch_cosine_similarity
from app.services.llm import LLMService, complete_text
from app.services.memory_service import MemoryService
from app.services.settings_service import SettingsService

logger = logging.getLogger(__name__)

# Keys the LLM is allowed to return; unknown keys are ignored.
KNOWN_KEYS = {
    "name",
    "age",
    "birthday",
    "city",
    "country",
    "occupation",
    "workplace",
    "interests",
    "relationship",
    "family",
    "language",
    "notes",
}

# Built-in keys that hold a list of values (the LLM appends, the owner manages
# items individually). Atomic keys (name, birthday, …) stay single-valued.
MULTI_BUILTIN_KEYS = {"interests", "family"}

# Human-readable labels for the built-in keys, per language. Used both for the
# Mini App and for the reply prompt (the model reads the label, not the slug).
BUILTIN_LABELS = {
    "ru": {
        "name": "Имя",
        "age": "Возраст",
        "birthday": "День рождения",
        "city": "Город",
        "country": "Страна",
        "occupation": "Профессия",
        "workplace": "Работа",
        "interests": "Интересы",
        "relationship": "Отношения",
        "family": "Семья",
        "language": "Язык",
        "notes": "Заметки",
    },
    "en": {
        "name": "Name",
        "age": "Age",
        "birthday": "Birthday",
        "city": "City",
        "country": "Country",
        "occupation": "Occupation",
        "workplace": "Workplace",
        "interests": "Interests",
        "relationship": "Relationship",
        "family": "Family",
        "language": "Language",
        "notes": "Notes",
    },
}

# Hard cap on how many values a multi-valued fact may accumulate.
MAX_FACT_VALUES = 15
REBUILD_BATCH_SIZE = 50

# WI-1.5: an incoming multi-value at or above this similarity to one already stored is treated
# as the same fact (e.g. "футбол" and "люблю футбол"), on top of the always-on exact match.
MULTI_VALUE_DEDUP_THRESHOLD = 0.83

_JSON_FENCE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL)


def _decode_values(raw: str) -> list[str]:
    """Decode a stored multi-valued fact into a list.

    New rows store a JSON array; legacy rows store a comma-separated string.
    Both are handled so existing data keeps working after the upgrade.
    """
    raw = (raw or "").strip()
    if not raw:
        return []
    if raw.startswith("["):
        try:
            data = json.loads(raw)
            if isinstance(data, list):
                return [str(v).strip() for v in data if str(v).strip()]
        except json.JSONDecodeError:
            pass
    # Legacy / plain: split on commas.
    return [part.strip() for part in raw.split(",") if part.strip()]


def _encode_values(values: list[str]) -> str:
    """Encode a list of values for storage as a JSON array string."""
    return json.dumps(values, ensure_ascii=False)


def _dedup(values: list[str]) -> list[str]:
    """Drop case-insensitive duplicates, preserving first-seen order."""
    seen: set[str] = set()
    out: list[str] = []
    for v in values:
        v = v.strip()
        if not v:
            continue
        low = v.casefold()
        if low in seen:
            continue
        seen.add(low)
        out.append(v)
    return out


def _parse_facts_json(raw: str, allowed_keys: frozenset[str]) -> dict[str, str]:
    """Extract a fact object from the LLM response, tolerating common safe variants."""
    text = raw.strip()
    m = _JSON_FENCE.search(text)
    if m:
        text = m.group(1).strip()
    data = _parse_fact_object(text)
    if data is None:
        start = text.find("{")
        end = text.rfind("}")
        if start == -1 or end == -1 or end <= start:
            return {}
        data = _parse_fact_object(text[start : end + 1])
    if data is None:
        return {}
    if not isinstance(data, dict):
        return {}
    return {
        k: str(v).strip()
        for k, v in data.items()
        if isinstance(k, str) and k in allowed_keys and v and str(v).strip()
    }


def _parse_fact_object(text: str) -> object | None:
    """Parse strict JSON first, then a Python literal emitted by some local models.

    ``ast.literal_eval`` accepts data literals only and never executes model output.
    """
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        try:
            return ast.literal_eval(text)
        except (TypeError, ValueError, SyntaxError):
            return None


def _build_extraction_messages(
    recent_messages: list[dict[str, str]],
    existing_facts: dict[str, str],
    language: str,
    extra_keys: list[tuple[str, str]] | None = None,
    multi_keys: set[str] | None = None,
) -> list[dict[str, str]]:
    """Build LLM prompt for fact extraction.

    extra_keys: list of (key, label) for owner-defined custom categories.
    They are appended to keys_hint so the LLM knows to extract them too.
    multi_keys: keys that may hold several values (the model should return them
    comma-separated within the string value for that key).
    """

    builtin_hint = (
        "name, age, birthday, city, country, occupation, workplace, "
        "interests, relationship, family, language, notes"
    )
    if extra_keys:
        custom_hint = ", ".join(f"{k} ({lbl})" for k, lbl in extra_keys)
        keys_hint = f"{builtin_hint}, {custom_hint}"
    else:
        keys_hint = builtin_hint

    multi_list = sorted(multi_keys) if multi_keys else []
    multi_hint_ru = (
        f" Ключи {', '.join(multi_list)} могут содержать несколько значений — "
        "перечисли их через запятую в одной строке."
        if multi_list
        else ""
    )
    multi_hint_en = (
        f" Keys {', '.join(multi_list)} may hold several values — "
        "list them comma-separated in a single string."
        if multi_list
        else ""
    )

    if language == "ru":
        system = (
            "Ты извлекаешь устойчивые факты только о Контакте из личной переписки. "
            "Возвращай ТОЛЬКО валидный JSON-объект без пояснений. "
            f"Допустимые ключи: {keys_hint}.{multi_hint_ru} "
            "Сообщения помечены ролями: Контакт — собеседница, Я — владелец аккаунта. "
            "Извлекай факт только из прямого утверждения Контакта о себе либо из её "
            "явного подтверждения. Сообщения Я используй лишь для понимания контекста: "
            "никогда не приписывай Контакту факты из сообщений Я. Не превращай в факты "
            "шутки, сарказм, вопросы, предположения, сравнения, цитаты, отрицания, разовые "
            "действия и случайные темы разговора. Не выводи родство, отношения, профессию, "
            "интерес или предпочтение по косвенным словам. Для family указывай связь с "
            "Контактом явно (например, 'сын Алексей'), только если она прямо подтверждена. "
            "В notes сохраняй только полезную устойчивую информацию, а не пересказ реплик. "
            "Уже известные факты ниже даны только как справка: не повторяй их без нового "
            "явного подтверждения в последних сообщениях. Возвращай только новые или прямо "
            "исправленные факты. Не придумывай. Значения — короткие строки на русском. "
            "Если надёжных новых фактов нет — верни пустой объект {}."
        )
        intro_existing = "Уже известные факты:" if existing_facts else ""
        intro_chat = "Последние сообщения (Я / Контакт):"
        ask = "Верни JSON с фактами о Контакте."
        owner_label, contact_label = "Я", "Контакт"
    else:
        system = (
            "You extract stable facts only about the Contact from a private chat. "
            "Return ONLY a valid JSON object with no explanation. "
            f"Allowed keys: {keys_hint}.{multi_hint_en} "
            "Messages have explicit roles: Contact is the correspondent and Me is the "
            "account owner. Extract a fact only from the Contact's direct statement about "
            "themself or their explicit confirmation. Use Me messages only for context; "
            "never attribute their content to the Contact. Do not store jokes, sarcasm, "
            "questions, guesses, comparisons, quotations, negations, one-off actions, or "
            "incidental conversation topics as facts. Do not infer family ties, relationships, "
            "occupation, interests, or preferences indirectly. For family, state the explicit "
            "relation to the Contact and only when directly confirmed. Notes must contain only "
            "useful durable information, never a message recap. Existing facts below are "
            "reference only: do not repeat them without fresh explicit confirmation in the "
            "recent messages. Return only new or explicitly corrected facts. Do not invent. "
            "Use short string values. If there are no reliable new facts, return {}."
        )
        intro_existing = "Already known facts:" if existing_facts else ""
        intro_chat = "Recent messages (Me / Contact):"
        ask = "Return JSON with facts about the Contact."
        owner_label, contact_label = "Me", "Contact"

    lines: list[str] = []
    if intro_existing:
        lines.append(intro_existing)
        lines.append(json.dumps(existing_facts, ensure_ascii=False))
        lines.append("")
    lines.append(intro_chat)
    for m in recent_messages:
        who = owner_label if m["role"] == "assistant" else contact_label
        lines.append(f"{who}: {m['content']}")
    lines.append("")
    lines.append(ask)

    return [
        {"role": "system", "content": system},
        {"role": "user", "content": "\n".join(lines)},
    ]


class ContactFactsService:
    """Extract and store durable facts about contacts."""

    def __init__(
        self,
        *,
        repository: ContactFactsRepository,
        memory_service: MemoryService,
        llm_service: LLMService,
        settings_service: SettingsService,
        refresh_interval: int,
        enabled: bool,
        categories_service=None,
        embedding_service: EmbeddingService | None = None,
        on_protected: Callable[[int, str, str, str], object] | None = None,
        health=None,
    ) -> None:
        self.repository = repository
        self.memory_service = memory_service
        self.llm_service = llm_service
        self.settings_service = settings_service
        self.refresh_interval = max(1, refresh_interval)
        self.enabled = enabled
        self.categories_service = categories_service
        self.embedding_service = embedding_service
        # WI-1.5 fast-follow: called (user_id, key, existing_value, rejected_value) whenever an
        # auto-extraction is protected against, so the owner can review it (e.g. as a learning
        # proposal). Never awaited: kept sync and best-effort, wrapped in try/except at the
        # call site, so a callback failure can never break fact extraction itself.
        self.on_protected = on_protected
        # Shared record of the last successful memory refresh and the retry
        # schedule after a provider failure (see MemoryHealthService).
        self.health = health
        self._in_progress: set[int] = set()
        self._tasks: set[asyncio.Task[None]] = set()

    def _allowed_keys(self) -> frozenset[str]:
        """Return the union of built-in and owner-defined custom keys."""
        custom = self.categories_service.list_keys() if self.categories_service else set()
        return frozenset(KNOWN_KEYS | custom)

    def _multi_keys(self) -> frozenset[str]:
        """Return all keys (built-in + custom) that hold a list of values."""
        custom = self.categories_service.multi_keys() if self.categories_service else set()
        return frozenset(MULTI_BUILTIN_KEYS | custom)

    def is_multi(self, key: str) -> bool:
        return key in self._multi_keys()

    def _label_map(self, language: str) -> dict[str, str]:
        """key -> human label, merging built-in (localized) and custom labels."""
        labels = dict(BUILTIN_LABELS.get(language, BUILTIN_LABELS["en"]))
        if self.categories_service:
            for c in self.categories_service.list_categories():
                labels[str(c["key"])] = str(c["label"])
        return labels

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def get_facts(self, user_id: int) -> list[ContactFact]:
        return self.repository.get_facts(user_id)

    def facts_as_dict(self, user_id: int) -> dict[str, str]:
        """Facts as flat key->string, with multi-valued lists joined by ', '.

        Used for prompt injection where a readable single line per key is wanted.
        """
        multi = self._multi_keys()
        out: dict[str, str] = {}
        for f in self.get_facts(user_id):
            if f.key in multi:
                out[f.key] = ", ".join(_decode_values(f.value))
            else:
                out[f.key] = f.value
        return out

    def facts_structured(self, user_id: int) -> dict[str, dict[str, object]]:
        """Facts as key -> values plus active provenance for the API/UI."""
        multi = self._multi_keys()
        try:
            language = self.settings_service.get_language(user_id)
        except Exception:
            language = "ru"
        labels = self._label_map(language)
        out: dict[str, dict[str, object]] = {}
        for f in self.get_facts(user_id):
            label = labels.get(f.key, f.key)
            provenance = {
                "source_message_id": f.source_message_id,
                "confidence": f.confidence,
                "first_observed_at": (
                    f.first_observed_at.isoformat() if f.first_observed_at else None
                ),
                "last_observed_at": f.last_observed_at.isoformat() if f.last_observed_at else None,
                "valid_from": f.valid_from.isoformat() if f.valid_from else None,
                "valid_until": f.valid_until.isoformat() if f.valid_until else None,
                "owner_confirmed": f.owner_confirmed,
                "version_id": f.version_id,
            }
            if f.key in multi:
                out[f.key] = {
                    "multi": True,
                    "values": _decode_values(f.value),
                    "label": label,
                    "provenance": provenance,
                }
            else:
                out[f.key] = {
                    "multi": False,
                    "values": [f.value],
                    "label": label,
                    "provenance": provenance,
                }
        return out

    def fact_history(self, user_id: int, key: str) -> list[dict[str, object]]:
        """Return inactive versions so the owner can review a changed fact's origin."""
        return [
            {
                "id": fact.id,
                "value": fact.value,
                "source_message_id": fact.source_message_id,
                "confidence": fact.confidence,
                "first_observed_at": (
                    fact.first_observed_at.isoformat() if fact.first_observed_at else None
                ),
                "last_observed_at": (
                    fact.last_observed_at.isoformat() if fact.last_observed_at else None
                ),
                "valid_from": fact.valid_from.isoformat() if fact.valid_from else None,
                "valid_until": fact.valid_until.isoformat() if fact.valid_until else None,
                "owner_confirmed": fact.owner_confirmed,
                "version_id": fact.version_id,
                "superseded_by": fact.superseded_by,
            }
            for fact in self.repository.get_history(user_id, key)
        ]

    def facts_for_prompt(self, user_id: int, language: str) -> dict[str, str]:
        """Facts as human-label -> value string, for injection into the reply prompt.

        The model reads the label (e.g. "Любимая еда"), never the raw slug
        (e.g. "lyubimaya_eda"), which it would otherwise have to decode.
        """
        labels = self._label_map(language)
        return {labels.get(k, k): v for k, v in self.facts_as_dict(user_id).items()}

    async def set_fact(
        self,
        user_id: int,
        key: str,
        value: str,
        *,
        source_message_id: int | None = None,
        confidence: float = 1.0,
        owner_confirmed: bool = True,
    ) -> str:
        """Set (single) or append (multi) a fact value.

        For multi keys, value may itself be comma-separated; all items are merged into the
        existing list (deduped exactly and, when an embedding service is configured, also by
        similarity — WI-1.5), then capped. For single keys the value overwrites, unless the
        active fact is owner-confirmed and this write is not: an owner-confirmed fact is never
        silently overwritten by a conflicting, less-authoritative value (WI-1.5).

        Returns "stored" (written or reconfirmed), "appended" (a multi-value list grew),
        "duplicate" (every incoming value already matched one stored, exactly or by
        similarity), "protected" (an owner-confirmed single fact refused a conflicting
        write — the active fact is unchanged), or "empty" (nothing left to store).
        """
        ensure_contact_key(user_id)
        allowed = self._allowed_keys()
        if key not in allowed:
            raise ValueError(f"Unknown fact key: {key!r}. Allowed: {sorted(allowed)}")

        if key in self._multi_keys():
            existing = self._current_values(user_id, key)
            if "," in value or value.strip().startswith("["):
                incoming = _decode_values(value)
            else:
                incoming = [value]
            merged = await self._merge_multi_values(user_id, key, existing, incoming)
            with contact_write() as allowed:
                if not allowed:
                    return "empty"
                if merged == existing:
                    return "duplicate" if existing else "empty"
                if merged:
                    self.repository.set_fact(
                        user_id,
                        key,
                        _encode_values(merged),
                        source_message_id=source_message_id,
                        confidence=confidence,
                        owner_confirmed=owner_confirmed,
                    )
                    return "appended"
                self.repository.delete_fact(user_id, key)
                return "empty"

        with contact_write() as allowed:
            if not allowed:
                return "empty"
            current = self._current_fact(user_id, key)
            if (
                current is not None
                and current.owner_confirmed
                and not owner_confirmed
                and current.value != value
            ):
                return "protected"
            self.repository.set_fact(
                user_id,
                key,
                value,
                source_message_id=source_message_id,
                confidence=confidence,
                owner_confirmed=owner_confirmed,
            )
            return "stored"

    async def _merge_multi_values(
        self, user_id: int, key: str, existing: list[str], incoming: list[str]
    ) -> list[str]:
        """Merge ``incoming`` into ``existing``: exact case-insensitive dedup always applies;

        with an embedding service configured, a semantic check additionally catches
        near-duplicate phrasings of the same value (WI-1.5). Fails open to exact-only
        matching if the embedding model is unreachable, so a fact write never blocks on it.
        """
        combined = _dedup(existing + incoming)
        if self.embedding_service is None:
            return combined[:MAX_FACT_VALUES]

        existing_cf = {v.casefold() for v in existing}
        candidates = [v for v in combined if v.casefold() not in existing_cf]
        if not candidates:
            return combined[:MAX_FACT_VALUES]

        pool_vectors: list[bytes] = []
        try:
            for pool_value in existing:
                if not work_is_current():
                    return existing
                pool_vectors.append(await self.embedding_service.embed(pool_value))
        except Exception:
            logger.warning(
                "Contact facts dedup: embedding unavailable for contact %s, key %s; "
                "falling back to exact matching only",
                user_id,
                key,
            )
            return combined[:MAX_FACT_VALUES]

        kept: list[str] = []
        for candidate in candidates:
            if not work_is_current():
                return existing
            try:
                candidate_vector = await self.embedding_service.embed(candidate)
            except Exception:
                kept.append(candidate)  # can't judge similarity; exact dedup already applied
                continue
            scores = batch_cosine_similarity(candidate_vector, pool_vectors) if pool_vectors else []
            if any(score >= MULTI_VALUE_DEDUP_THRESHOLD for score in scores):
                continue  # near-duplicate of something already kept
            kept.append(candidate)
            pool_vectors.append(candidate_vector)

        return _dedup(existing + kept)[:MAX_FACT_VALUES]

    def remove_fact_value(self, user_id: int, key: str, value: str) -> None:
        """Remove a single value from a multi-valued fact (no-op for single keys).

        If the last value is removed, the whole key is deleted.
        """
        if key not in self._multi_keys():
            # Single-valued: removing "the value" just deletes the fact.
            self.repository.delete_fact(user_id, key)
            return
        remaining = [
            v for v in self._current_values(user_id, key) if v.casefold() != value.casefold()
        ]
        if remaining:
            self.repository.set_fact(
                user_id,
                key,
                _encode_values(remaining),
                confidence=1.0,
                owner_confirmed=True,
            )
        else:
            self.repository.delete_fact(user_id, key)

    def _current_fact(self, user_id: int, key: str) -> ContactFact | None:
        for f in self.get_facts(user_id):
            if f.key == key:
                return f
        return None

    def _current_values(self, user_id: int, key: str) -> list[str]:
        fact = self._current_fact(user_id, key)
        return _decode_values(fact.value) if fact else []

    def delete_fact(self, user_id: int, key: str) -> None:
        self.repository.delete_fact(user_id, key)

    def clear_facts(self, user_id: int) -> None:
        self.repository.clear_facts(user_id)

    def schedule_extraction(self, user_id: int) -> None:
        """Fire-and-forget fact extraction on the running event loop."""
        if not self.enabled:
            return
        try:
            task = asyncio.create_task(self.maybe_extract(user_id))
        except RuntimeError:
            return
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def maybe_extract(self, user_id: int) -> None:
        """Extract facts if enough new messages have arrived since last extraction."""
        if (
            not work_is_current()
            or not self.enabled
            or is_assistant_key(user_id)
            or user_id in self._in_progress
        ):
            return

        if self.health is not None and not self.health.can_attempt(user_id):
            return

        total = self.memory_service.count_messages(user_id)
        meta = self.repository.get_meta(user_id)
        last_count = meta.last_message_count if meta else 0
        delta = total - last_count
        if delta < self.refresh_interval:
            return

        self._in_progress.add(user_id)
        try:
            await self._do_extract(user_id, total)
            if self.health is not None:
                self.health.record_success(user_id)
        except Exception as exc:
            if self.health is not None:
                self.health.record_failure(user_id, str(exc) or exc.__class__.__name__)
            logger.exception("Failed to extract facts for contact %s", user_id)
        finally:
            self._in_progress.discard(user_id)

    # ------------------------------------------------------------------
    # Internal
    # ------------------------------------------------------------------

    async def _do_extract(self, user_id: int, total: int) -> None:
        recent = self.memory_service.recent_messages(user_id)
        if not recent:
            return

        existing = self.facts_as_dict(user_id)
        language = self.settings_service.get_language(user_id)
        extra_categories = (
            [(str(c["key"]), str(c["label"])) for c in self.categories_service.list_categories()]
            if self.categories_service
            else None
        )
        allowed_keys = self._allowed_keys()
        multi_keys = set(self._multi_keys())
        prompt = _build_extraction_messages(
            [{"role": m.role, "content": m.content} for m in recent],
            existing,
            language,
            extra_keys=extra_categories,
            multi_keys=multi_keys,
        )
        raw = (
            await complete_text(self.llm_service, prompt, purpose="facts", contact_user_id=user_id)
        ).strip()
        if not work_is_current():
            return
        new_facts = _parse_facts_json(raw, allowed_keys)

        source_message_id = self._latest_contact_message_id(recent)
        # Merge: owner-approved API writes retain confidence 1.0; extracted facts
        # are attributable to the latest contact message in this extraction window.
        protected = 0
        for key, value in new_facts.items():
            outcome = await self.set_fact(
                user_id,
                key,
                value,
                source_message_id=source_message_id,
                confidence=0.6,
                owner_confirmed=False,
            )
            if outcome == "protected":
                protected += 1
                if self.on_protected is not None:
                    try:
                        with contact_write() as allowed:
                            if not allowed:
                                return
                            self.on_protected(user_id, key, existing.get(key, ""), value)
                    except Exception:
                        logger.exception(
                            "on_protected callback failed for contact %s, key %s", user_id, key
                        )

        with contact_write() as allowed:
            if not allowed:
                return
            self.repository.set_meta(user_id, total)
        logger.info(
            "Facts extracted for contact %s: %d facts, %d updated, %d protected",
            user_id,
            len(self.facts_as_dict(user_id)),
            len(new_facts),
            protected,
        )

    async def rebuild(self, user_id: int) -> dict[str, str]:
        """Re-extract facts from the full history in chronological batches.

        The batches are collected first and written afterwards, so a provider
        failure leaves the previous facts (and their dates) untouched.
        """

        if not self.enabled:
            return {}
        if user_id in self._in_progress:
            raise RuntimeError("Fact extraction is already in progress")

        self._in_progress.add(user_id)
        try:
            total = self.memory_service.count_messages(user_id)
            language = self.settings_service.get_language(user_id)
            extra_categories = (
                [
                    (str(c["key"]), str(c["label"]))
                    for c in self.categories_service.list_categories()
                ]
                if self.categories_service
                else None
            )
            allowed_keys = self._allowed_keys()
            multi_keys = set(self._multi_keys())

            existing_rows = self.repository.get_facts(user_id)
            existing_keys = {fact.key for fact in existing_rows}
            # Owner-confirmed facts are never dropped by a model pass.
            protected_keys = {fact.key for fact in existing_rows if fact.owner_confirmed}
            staged: dict[str, tuple[str, int | None]] = {}
            offset = 0
            while offset < total:
                if not work_is_current():
                    return {}
                messages = self.memory_service.messages_slice(
                    user_id, offset=offset, limit=REBUILD_BATCH_SIZE
                )
                if not messages:
                    break
                prompt = _build_extraction_messages(
                    [{"role": m.role, "content": m.content} for m in messages],
                    {key: value for key, (value, _) in staged.items()},
                    language,
                    extra_keys=extra_categories,
                    multi_keys=multi_keys,
                )
                raw = (
                    await complete_text(
                        self.llm_service, prompt, purpose="facts", contact_user_id=user_id
                    )
                ).strip()
                if not work_is_current():
                    return {}
                source_message_id = self._latest_contact_message_id(messages)
                for key, value in _parse_facts_json(raw, allowed_keys).items():
                    staged[key] = (value, source_message_id)
                offset += len(messages)

            if not staged:
                # An empty answer is not a reason to erase what is already known.
                if self.health is not None:
                    self.health.record_failure(user_id, "Модель не вернула фактов")
                return self.facts_as_dict(user_id)

            for key, (value, source_message_id) in staged.items():
                await self.set_fact(
                    user_id,
                    key,
                    value,
                    source_message_id=source_message_id,
                    confidence=0.6,
                    owner_confirmed=False,
                )
            # Keys the model no longer mentions are dropped only after the new
            # ones are safely stored, so a failure midway never empties memory.
            for key in existing_keys - set(staged) - protected_keys:
                with contact_write() as allowed:
                    if not allowed:
                        break
                    self.delete_fact(user_id, key)

            with contact_write() as allowed:
                if not allowed:
                    return {}
                self.repository.set_meta(user_id, total)
            if self.health is not None:
                self.health.record_success(user_id)
            facts = self.facts_as_dict(user_id)
            logger.info(
                "Facts rebuilt for contact %s from %d msgs: %d facts",
                user_id,
                offset,
                len(facts),
            )
            return facts
        except Exception as exc:
            if self.health is not None:
                self.health.record_failure(user_id, str(exc) or exc.__class__.__name__)
            raise
        finally:
            self._in_progress.discard(user_id)

    @staticmethod
    def _latest_contact_message_id(messages: list[object]) -> int | None:
        for message in reversed(messages):
            if getattr(message, "role", None) == "user":
                message_id = getattr(message, "id", None)
                return int(message_id) if message_id is not None else None
        return None
