"""Track the health of the derived memory and bound automatic retries.

The rolling summary, the extracted facts and the learned style are rebuilt in
the background after new messages. When the model provider is down every new
message would start another doomed attempt, so failures are recorded durably
and automatic refreshes back off until the provider recovers. The owner still
sees when the memory was last refreshed successfully and can rebuild manually
at any time.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta

from app.database.repositories.memory_refresh import MemoryRefreshRepositoryImpl
from app.models.memory import MemoryRefreshState

logger = logging.getLogger(__name__)

# 1 min, 2, 4, … up to one hour between automatic attempts after a failure.
BACKOFF_BASE_SECONDS = 60
BACKOFF_MAX_SECONDS = 3600


class MemoryHealthService:
    """Durable record of refresh attempts plus a bounded retry schedule."""

    def __init__(
        self,
        repository: MemoryRefreshRepositoryImpl,
        *,
        backoff_base_seconds: int = BACKOFF_BASE_SECONDS,
        backoff_max_seconds: int = BACKOFF_MAX_SECONDS,
    ) -> None:
        self.repository = repository
        self.backoff_base_seconds = max(1, backoff_base_seconds)
        self.backoff_max_seconds = max(self.backoff_base_seconds, backoff_max_seconds)

    def state(self, user_id: int) -> MemoryRefreshState | None:
        return self.repository.get(user_id)

    def can_attempt(self, user_id: int, *, now: datetime | None = None) -> bool:
        """False while a previous failure is still backing off."""

        state = self.repository.get(user_id)
        if state is None or state.last_status != "failed" or state.retry_after is None:
            return True
        return _now(now) >= state.retry_after

    def retry_delay_seconds(self, failed_attempts: int) -> int:
        exponent = max(0, failed_attempts - 1)
        return min(self.backoff_base_seconds * (2**exponent), self.backoff_max_seconds)

    def record_success(self, user_id: int, *, now: datetime | None = None) -> None:
        self.repository.record_success(user_id, at=_now(now))

    def record_failure(
        self,
        user_id: int,
        error: str,
        *,
        now: datetime | None = None,
    ) -> MemoryRefreshState:
        """Count the failure and push the next automatic attempt into the future."""

        at = _now(now)
        previous = self.repository.get(user_id)
        attempts = (previous.failed_attempts if previous else 0) + 1
        retry_after = at + timedelta(seconds=self.retry_delay_seconds(attempts))
        self.repository.record_failure(
            user_id,
            at=at,
            error=error or "Memory refresh failed",
            failed_attempts=attempts,
            retry_after=retry_after,
            last_success_at=previous.last_success_at if previous else None,
        )
        logger.warning(
            "Memory refresh failed for contact %s (attempt %s), next automatic attempt after %s",
            user_id,
            attempts,
            retry_after.isoformat(),
        )
        updated = self.repository.get(user_id)
        assert updated is not None
        return updated

    def clear(self, user_id: int) -> None:
        self.repository.delete(user_id)


def _now(value: datetime | None) -> datetime:
    return value if value is not None else datetime.now().astimezone()
