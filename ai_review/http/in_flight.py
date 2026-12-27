"""The tool calls running now (design §2.1, Serving). A stop waits for them before it closes the idle MCP
streams, so a publish in progress is not cut off (the review of the Tier 3 MR, 2026-12-25)."""

import asyncio
import contextlib
from collections.abc import AsyncIterator


class InFlight:
    def __init__(self) -> None:
        self.running = 0
        self._idle = asyncio.Event()
        self._idle.set()

    @contextlib.asynccontextmanager
    async def call(self) -> AsyncIterator[None]:
        self.running += 1
        self._idle.clear()
        try:
            yield
        finally:
            self.running -= 1
            if not self.running:
                self._idle.set()

    async def idle(self) -> None:
        """Returns when no call is running."""
        await self._idle.wait()
