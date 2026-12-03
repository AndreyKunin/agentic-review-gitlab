"""Simple working stand-ins used by unit tests (test plan: fakes over mocks)."""


class FakeClock:
    """A clock that never waits: sleep() records the wait and moves time forward."""

    def __init__(self, start_ms: int = 0) -> None:
        self.now_ms = start_ms
        self.sleeps: list[float] = []

    def monotonic_ms(self) -> int:
        return self.now_ms

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now_ms += round(seconds * 1000)

    def advance(self, milliseconds: int) -> None:
        self.now_ms += milliseconds
