"""Local-model priority (WI-2.4): a contact's reply never waits behind the assistant."""

from __future__ import annotations

import asyncio

import pytest

from app.models.generation import GenerationRequest, GenerationResult
from app.services.llm import LLMService
from app.services.local_model_priority import LocalModelPriorityGate

MESSAGES = [{"role": "user", "content": "привет"}]


def result(text: str = "ok") -> GenerationResult:
    return GenerationResult(
        text=text,
        provider="test",
        model="test-model",
        response_id="r1",
        input_tokens=1,
        output_tokens=1,
        cached_tokens=0,
        finish_reason="stop",
        latency_ms=1,
    )


# -- the gate itself, independent of LLMService -------------------------------------------


@pytest.mark.asyncio
async def test_wait_for_priority_returns_immediately_with_no_contact_call() -> None:
    gate = LocalModelPriorityGate()
    await asyncio.wait_for(gate.wait_for_priority(), timeout=0.1)


@pytest.mark.asyncio
async def test_wait_for_priority_blocks_while_a_contact_call_is_in_flight() -> None:
    gate = LocalModelPriorityGate()
    async with gate.contact_call():
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(gate.wait_for_priority(), timeout=0.05)
    await asyncio.wait_for(gate.wait_for_priority(), timeout=0.1)  # clear once it exits


@pytest.mark.asyncio
async def test_the_gate_stays_closed_until_every_overlapping_contact_call_exits() -> None:
    gate = LocalModelPriorityGate()
    async with gate.contact_call():
        async with gate.contact_call():
            pass  # the inner one exits; the outer one is still in flight
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(gate.wait_for_priority(), timeout=0.05)
    await asyncio.wait_for(gate.wait_for_priority(), timeout=0.1)


@pytest.mark.asyncio
async def test_contact_call_reopens_the_gate_even_if_the_block_raises() -> None:
    gate = LocalModelPriorityGate()
    with pytest.raises(RuntimeError):
        async with gate.contact_call():
            raise RuntimeError("boom")
    await asyncio.wait_for(gate.wait_for_priority(), timeout=0.1)


# -- wired into LLMService.complete() -------------------------------------------------------


@pytest.mark.asyncio
async def test_an_assistant_call_waits_while_a_contact_call_is_in_flight() -> None:
    gate = LocalModelPriorityGate()
    order: list[str] = []
    contact_started = asyncio.Event()
    release_contact = asyncio.Event()

    class ContactProvider:
        provider_name = model = "p"

        async def generate(self, request: GenerationRequest) -> GenerationResult:
            order.append("contact:start")
            contact_started.set()
            await release_contact.wait()
            order.append("contact:end")
            return result()

    class AssistantProvider:
        provider_name = model = "p"

        async def generate(self, request: GenerationRequest) -> GenerationResult:
            order.append("assistant:start")
            return result()

    contact = LLMService(ContactProvider(), priority_gate=gate)
    assistant = LLMService(AssistantProvider(), priority_gate=gate, is_assistant=True)

    contact_task = asyncio.create_task(contact.complete(MESSAGES, purpose="reply"))
    await contact_started.wait()
    assistant_task = asyncio.create_task(assistant.complete(MESSAGES, purpose="assistant"))
    await asyncio.sleep(0)  # give the assistant task a chance to run up to its own await point
    assert "assistant:start" not in order  # it is still waiting behind the contact call

    release_contact.set()
    await contact_task
    await assistant_task
    assert order == ["contact:start", "contact:end", "assistant:start"]


@pytest.mark.asyncio
async def test_a_contact_call_never_waits_for_an_in_flight_assistant_call() -> None:
    gate = LocalModelPriorityGate()
    order: list[str] = []
    assistant_started = asyncio.Event()
    release_assistant = asyncio.Event()

    class AssistantProvider:
        provider_name = model = "p"

        async def generate(self, request: GenerationRequest) -> GenerationResult:
            order.append("assistant:start")
            assistant_started.set()
            await release_assistant.wait()
            order.append("assistant:end")
            return result()

    class ContactProvider:
        provider_name = model = "p"

        async def generate(self, request: GenerationRequest) -> GenerationResult:
            order.append("contact:start")
            order.append("contact:end")
            return result()

    assistant = LLMService(AssistantProvider(), priority_gate=gate, is_assistant=True)
    contact = LLMService(ContactProvider(), priority_gate=gate)

    assistant_task = asyncio.create_task(assistant.complete(MESSAGES, purpose="assistant"))
    await assistant_started.wait()
    await asyncio.wait_for(contact.complete(MESSAGES, purpose="reply"), timeout=0.2)
    assert order[:3] == ["assistant:start", "contact:start", "contact:end"]

    release_assistant.set()
    await assistant_task


@pytest.mark.asyncio
async def test_two_assistant_calls_do_not_block_each_other() -> None:
    """The gate only ever protects a contact call; assistant calls run freely among themselves."""

    gate = LocalModelPriorityGate()

    class SlowProvider:
        provider_name = model = "p"

        async def generate(self, request: GenerationRequest) -> GenerationResult:
            await asyncio.sleep(0.05)
            return result()

    assistant = LLMService(SlowProvider(), priority_gate=gate, is_assistant=True)
    await asyncio.wait_for(
        asyncio.gather(
            assistant.complete(MESSAGES, purpose="assistant"),
            assistant.complete(MESSAGES, purpose="assistant"),
        ),
        timeout=0.15,  # would time out if they ran one after another instead of concurrently
    )


@pytest.mark.asyncio
async def test_with_no_gate_configured_nothing_waits_on_anything() -> None:
    """The default (no explicit priority_gate): behaviour is exactly as before WI-2.4."""

    class Provider:
        provider_name = model = "p"

        async def generate(self, request: GenerationRequest) -> GenerationResult:
            return result()

    contact = LLMService(Provider())
    assistant = LLMService(Provider(), is_assistant=True)
    assert await contact.complete(MESSAGES) == "ok"
    assert await assistant.complete(MESSAGES, purpose="assistant") == "ok"
