"""llm-emu: an AI-provider emulator for tests (test plan §2.2).

Speaks provider protocols (plan step 3: OpenAI Chat Completions; step 4: the others), answers from scripted
scenarios, injects faults on command, logs every request, and counts tokens by a fixed rule (characters ÷ 4,
rounded up) so budget tests have exact expectations. Control API on a separate app/port:
``POST /_emu/scenarios``, ``POST /_emu/faults``, ``GET /_emu/requests`` (``?after=n``: once there are
more than n), ``POST /_emu/release`` (what a ``hang`` or ``hang_body`` fault holds answers),
``POST /_emu/reset``.
"""
