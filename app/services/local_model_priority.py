"""Local-model priority: a contact's reply must never wait behind the assistant (WI-2.4).

Only matters when the contact and assistant LLM groups resolve to the *same* backend (no
explicit ``ASSISTANT_LLM_*`` override — see ADR 0003 / ``resolve_assistant_llm``): then both
``LLMService`` instances share one of these gates. A contact call marks itself in flight for its
duration; an assistant call waits until no contact call is in flight before it starts, so a burst
of assistant chatter can never queue up ahead of a contact's reply, or start running underneath
one that is already in progress.

Not a hard exclusion lock and not fair scheduling: once an assistant call has passed the gate it
keeps running to completion (no preemption), and a contact call that arrives after it started is
unaffected either way, because a contact call never waits on anything. The only guarantee is the
one the spec asks for: the assistant never has a head start ahead of a contact reply.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager


class LocalModelPriorityGate:
    def __init__(self) -> None:
        self._in_flight = 0
        self._clear = asyncio.Event()
        self._clear.set()  # no contact call in flight yet

    @asynccontextmanager
    async def contact_call(self) -> AsyncIterator[None]:
        """Mark one contact call in flight on this backend for the duration of the block."""

        self._in_flight += 1
        self._clear.clear()
        try:
            yield
        finally:
            self._in_flight -= 1
            if self._in_flight <= 0:
                self._in_flight = 0
                self._clear.set()

    async def wait_for_priority(self) -> None:
        """Block until no contact call is in flight on this backend."""

        await self._clear.wait()
