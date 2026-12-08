"""F-DOC-01 (test plan §4; design §11): the README's generated parts and openapi.json are what the code gives.

Runs the real command, as a developer would before committing, in the dev image — the repository as it was
built into the image (``/app``). It reads only that checkout: no service, no network.
"""

import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]


def test_f_doc_01_the_readme_is_up_to_date() -> None:
    result = subprocess.run(
        ["ai-review", "docs", "readme", "--check", "--root", str(REPO)],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert (result.returncode, result.stdout) == (0, "docs: up to date\n"), result.stderr
