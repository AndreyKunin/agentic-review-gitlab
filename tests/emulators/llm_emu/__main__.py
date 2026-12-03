"""Run llm-emu: ``python -m tests.emulators.llm_emu [--host H] [--port P] [--control-port C]``."""

import argparse
import asyncio
from collections.abc import Sequence

import uvicorn

from tests.emulators.llm_emu.app import create_emulator


def build_configs(argv: Sequence[str] | None = None) -> tuple[uvicorn.Config, uvicorn.Config]:
    parser = argparse.ArgumentParser(prog="llm-emu", description="AI-provider emulator for tests.")
    parser.add_argument("--host", default="127.0.0.1", help="Address to listen on.")
    parser.add_argument("--port", type=int, default=8080, help="Port of the provider API.")
    parser.add_argument("--control-port", type=int, default=8081, help="Port of the test-only control API.")
    args = parser.parse_args(argv)
    if args.port == args.control_port:
        parser.error("--port and --control-port must differ")
    emulator = create_emulator()
    return (
        uvicorn.Config(emulator.api, host=args.host, port=args.port, log_level="warning"),
        uvicorn.Config(emulator.control, host=args.host, port=args.control_port, log_level="warning"),
    )


async def _serve(configs: tuple[uvicorn.Config, uvicorn.Config]) -> None:
    await asyncio.gather(*(uvicorn.Server(config).serve() for config in configs))


if __name__ == "__main__":  # pragma: no cover - started by the functional environment (plan step 11)
    asyncio.run(_serve(build_configs()))
