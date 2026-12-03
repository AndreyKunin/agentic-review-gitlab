"""F-ADP-01…07 (test plan §4.3): F-GATE-01 and F-GATE-04 once per adapter, against its protocol in llm-emu.

The same job, the same scenario, the same outcomes, whichever of the seven adapters the installation uses —
Vertex twice, for its Gemini and its Claude models. Each adapter authenticates as it would in production: API
keys from the environment, SigV4 for Bedrock, a Google service-account key for Vertex (its token endpoint is
llm-emu).
"""

import pytest

from tests.fixtures.samples import BASE_FILES
from tests.functional.harness import ADAPTERS, Harness
from tests.functional.test_tier1 import FIX_SCENARIO
from tests.unit.engine.test_engine_with_emu import SCENARIO


@pytest.mark.parametrize("adapter", list(ADAPTERS))
def test_f_adp_gate_01_and_04_with_each_adapter(env: Harness, adapter: str) -> None:
    env.scenario(SCENARIO)
    mr = env.mr()
    defaults = env.defaults(adapter)
    first = env.run(mr, defaults=defaults)
    assert first.code == 1, first.out + first.err
    assert len(env.threads(mr)) == 2
    env.push(mr, {"services/pipeline/db.py": BASE_FILES["services/pipeline/db.py"]})
    env.scenario(FIX_SCENARIO)
    fixed = env.run(mr, defaults=defaults)
    assert fixed.code == 0, fixed.out + fixed.err
    assert env.state_block(mr)["gate"] == "clear"  # type: ignore[index]
