"""The tool calls running now, which a stop waits for (design §2.1, Serving)."""

import asyncio

from ai_review.http.in_flight import InFlight


async def test_idle_at_once_without_calls() -> None:
    calls = InFlight()
    async with asyncio.timeout(1):
        await calls.idle()
    assert calls.running == 0


async def test_idle_when_the_last_running_call_ends() -> None:
    calls = InFlight()
    first, second = asyncio.Event(), asyncio.Event()

    async def call(done: asyncio.Event) -> None:
        async with calls.call():
            await done.wait()

    tasks = [asyncio.create_task(call(first)), asyncio.create_task(call(second))]
    await asyncio.sleep(0)
    idle = asyncio.create_task(calls.idle())
    first.set()
    await asyncio.sleep(0.01)
    assert calls.running == 1 and not idle.done()
    second.set()
    async with asyncio.timeout(1):
        await idle
    await asyncio.gather(*tasks)
    assert calls.running == 0


async def test_a_call_that_fails_still_ends() -> None:
    calls = InFlight()
    try:
        async with calls.call():
            raise RuntimeError("GitLab broke off")
    except RuntimeError:
        pass
    assert calls.running == 0
