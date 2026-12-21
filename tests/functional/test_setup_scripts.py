"""The Tier 2 setup scripts (deploy/setup; user decision 2026-12-12): install, upgrade and uninstall on
Compose, Kubernetes and AWS, in the test container (root: /opt/ai-review is its own). Stand-ins for docker,
kubectl, helm, aws and sudo record every call; ``docker run`` runs its command here (the reviewer's own
``ai-review`` and ``python``), with the mounted paths mapped, so defaults.yaml is the real template and the
webhooks are made in gitlab-emu."""

import json
import os
import shutil
import stat
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from tests.functional.harness import GITLAB, OPS_TOKEN, Harness

REPO = Path(__file__).resolve().parents[2]
SETUP = REPO / "deploy" / "setup"
CONFIG = Path("/opt/ai-review")
IMAGE = "registry.test/platform/ai-review@sha256:" + "a" * 64

STUB = r"""#!/usr/bin/env python3
import json, os, shutil, subprocess, sys
from pathlib import Path
name, args = Path(sys.argv[0]).name, sys.argv[1:]
state = Path(os.environ["STUB_STATE"])
stdin = "" if sys.stdin.isatty() else None
entry = {"cmd": name, "args": args}
def log(**extra):
    with open(state / "log.jsonl", "a") as f:
        f.write(json.dumps({**entry, **extra}) + "\n")
if name == "sudo":
    log(); os.execvp(args[0], args)
if name == "docker" and args[0] == "run":
    mounts, env, rest = {}, dict(os.environ), args[1:]
    while rest[0].startswith("-"):
        option = rest.pop(0)
        if option in ("-v", "--volume"):
            source, target = rest.pop(0).split(":")[:2]; mounts[target] = source
        elif option in ("-e", "--env"):
            pair = rest.pop(0)
            if "=" in pair: key, _, value = pair.partition("="); env[key] = value
        elif option in ("--user", "--network", "--tmpfs"):
            rest.pop(0)
    image, command = rest[0], rest[1:]
    def mapped(arg):
        for target, source in mounts.items():
            if arg == target or arg.startswith(target + "/"):
                return source + arg[len(target):]
        return arg
    log(image=image, command=command)
    sys.exit(subprocess.run([mapped(a) for a in command], env=env).returncode)
if name == "docker":
    log()
    if args[:2] == ["compose", "version"] or "version" in args[:1]: print("v2")
    if "exec" in args: print("secrets ok")
    sys.exit(0)
if name == "kubectl":
    text = sys.stdin.read() if "-f" in args and "-" in args else ""
    log(stdin=text)
    secret = state / "secret.env"
    joined = " ".join(args)
    if "create secret generic" in joined:
        source = next(a.split("=", 1)[1] for a in args if a.startswith("--from-env-file="))
        print("kind: Secret\n" + Path(source).read_text())
    elif "apply" in args and text.startswith("kind: Secret"):
        secret.write_text(text.split("\n", 1)[1])
    elif "get secret" in joined:
        if not secret.exists(): sys.exit(1)
        if "index .data" in joined:
            wanted = joined.split('index .data "')[1].split('"')[0]
            found = [l for l in secret.read_text().splitlines() if l.startswith(wanted + "=")]
            print(found[0].split("=", 1)[1], end="")
        elif "range" in joined:
            print(secret.read_text(), end="")
    sys.exit(0)
if name == "helm":
    files = {a: Path(a).read_text() for a in args if Path(a).is_file()}
    files |= {a: Path(a.split("=", 1)[1]).read_text() for a in args if a.startswith("defaults=")}
    log(files=files); sys.exit(0)
if name == "aws":
    store = state / "aws.json"
    log()
    if "get-secret-value" in args:
        if not store.exists(): sys.exit(254)
        print(store.read_text())
    elif "create-secret" in args or "put-secret-value" in args:
        store.write_text(Path(args[args.index("--secret-string") + 1].removeprefix("file://")).read_text())
    elif "delete-secret" in args:
        store.unlink(missing_ok=True)
    sys.exit(0)
"""


@pytest.fixture
def stubs(tmp_path: Path) -> Iterator[Path]:
    bin_dir, state = tmp_path / "bin", tmp_path / "state"
    bin_dir.mkdir()
    state.mkdir()
    for name in ("docker", "kubectl", "helm", "aws", "sudo"):
        path = bin_dir / name
        path.write_bytes(STUB.encode())
        path.chmod(path.stat().st_mode | stat.S_IEXEC)
    shutil.rmtree(CONFIG, ignore_errors=True)
    yield state
    shutil.rmtree(CONFIG, ignore_errors=True)


def run(state: Path, script: str, *args: str, **secrets: str) -> subprocess.CompletedProcess[str]:
    env = {
        **{k: v for k, v in os.environ.items() if not k.startswith(("GITLAB_", "AI_REVIEW_"))},
        "PATH": f"{state.parent / 'bin'}{os.pathsep}{os.environ['PATH']}",
        "STUB_STATE": str(state),
        **secrets,
    }
    return subprocess.run(
        ["sh", str(SETUP / script), *args], env=env, capture_output=True, text=True, timeout=300,
        stdin=subprocess.DEVNULL,
    )  # fmt: skip


def calls(state: Path, cmd: str | None = None) -> list[dict[str, Any]]:
    path = state / "log.jsonl"
    found = [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
    return [c for c in found if cmd is None or c["cmd"] == cmd]


def lines(path: Path) -> dict[str, str]:
    return dict(line.split("=", 1) for line in path.read_text().splitlines() if "=" in line)


INSTALL = ("--install", "--image", IMAGE, "--gitlab-url", "https://gitlab.test", "--adapter", "openai",
           "--model", "gpt-x", "--service-url", "https://ai-review.test")  # fmt: skip
SECRETS = {"GITLAB_API_TOKEN": "glpat-bot", "AI_REVIEW_MODEL_API_KEY": "sk-key"}


# ── Docker Compose ───────────────────────────────────────────────────────────


def test_compose_install_writes_everything_in_opt_ai_review_and_starts(stubs: Path) -> None:
    done = run(stubs, "setup-compose.sh", *INSTALL, "--port", "8090", "--env", "LOG_LEVEL=DEBUG", **SECRETS)
    assert done.returncode == 0, done.stderr
    defaults = yaml.safe_load((CONFIG / "defaults.yaml").read_bytes())
    assert (defaults["model"]["adapter"], defaults["model"]["model"]) == ("openai", "gpt-x")
    assert lines(CONFIG / ".env") == {
        "AI_REVIEW_IMAGE": IMAGE, "AI_REVIEW_HOST_PORT": "8090", "AI_REVIEW_LISTEN": "127.0.0.1"
    }  # fmt: skip
    env = lines(CONFIG / "service.env")
    wanted = {"GITLAB_URL": "https://gitlab.test", "GITLAB_API_TOKEN": "glpat-bot",
              "AI_REVIEW_MODEL_API_KEY": "sk-key", "LOG_LEVEL": "DEBUG"}  # fmt: skip
    assert {k: env[k] for k in wanted} == wanted
    assert len(env["GITLAB_WEBHOOK_SECRET"]) == 64  # generated: 32 random bytes
    assert stat.S_IMODE((CONFIG / "service.env").stat().st_mode) == 0o600
    assert (CONFIG / "compose.yaml").read_bytes() == (
        REPO / "deploy" / "compose" / "compose.yaml"
    ).read_bytes()
    composed = [c["args"] for c in calls(stubs, "docker") if c["args"][0] == "compose"]
    assert ["compose", "-p", "ai-review", "--project-directory", str(CONFIG), "-f", f"{CONFIG}/compose.yaml",
            "up", "-d", "--wait"] in composed  # fmt: skip
    assert any("secrets" in a and "check" in a for a in composed)
    saved = (CONFIG / "setup.env").read_text()
    assert "glpat-bot" not in saved and "sk-key" not in saved and "PORT='8090'" in saved  # no secret kept
    assert "webhooks: no --webhook-group" in done.stderr


def test_an_existing_defaults_file_is_kept_without_a_terminal_to_ask(stubs: Path) -> None:
    run(stubs, "setup-compose.sh", *INSTALL, **SECRETS)
    edited = (CONFIG / "defaults.yaml").read_text().replace("gpt-x", "gpt-edited")
    (CONFIG / "defaults.yaml").write_text(edited)
    done = run(stubs, "setup-compose.sh", *INSTALL, **SECRETS)
    assert done.returncode == 0, done.stderr
    assert f"keeping {CONFIG}/defaults.yaml" in done.stderr
    assert "gpt-edited" in (CONFIG / "defaults.yaml").read_text()


def test_install_without_the_bot_token_and_no_terminal_stops(stubs: Path) -> None:
    done = run(stubs, "setup-compose.sh", *INSTALL)
    assert done.returncode == 2 and "GITLAB_API_TOKEN is required" in done.stderr


def in_terminal(
    state: Path, script: str, *args: str, answers: str, **secrets: str
) -> subprocess.CompletedProcess[str]:
    """Runs a setup script with a terminal as its input, which already holds the typed answers."""
    openpty = getattr(os, "openpty")  # noqa: B009 - Unix only; the functional suite runs on Linux
    leader, follower = openpty()
    try:
        os.write(leader, answers.encode())
        env = {
            **{k: v for k, v in os.environ.items() if not k.startswith(("GITLAB_", "AI_REVIEW_"))},
            "PATH": f"{state.parent / 'bin'}{os.pathsep}{os.environ['PATH']}",
            "STUB_STATE": str(state),
            **secrets,
        }
        return subprocess.run(
            ["sh", str(SETUP / script), *args], env=env, capture_output=True, text=True, timeout=300,
            stdin=follower,
        )  # fmt: skip
    finally:
        os.close(follower)
        os.close(leader)


WITHOUT_ADDRESS = INSTALL[:-2]


def test_install_without_the_service_address_and_no_terminal_stops(stubs: Path) -> None:
    done = run(stubs, "setup-compose.sh", *WITHOUT_ADDRESS, **SECRETS)
    assert done.returncode == 2 and "--service-url is required" in done.stderr


def test_install_asks_for_the_service_address_and_the_webhook_group_which_may_be_empty(stubs: Path) -> None:
    done = in_terminal(
        stubs, "setup-compose.sh", *WITHOUT_ADDRESS, answers="https://asked.test\n\n", **SECRETS
    )
    assert done.returncode == 0, done.stderr
    assert "The service's address" in done.stderr and "comment webhooks (empty: none)" in done.stderr
    saved = lines(CONFIG / "setup.env")
    assert (saved["SERVICE_URL"], saved["WEBHOOK_GROUP"]) == ("'https://asked.test'", "''")
    assert "webhooks: no --webhook-group" in done.stderr


def test_compose_upgrade_applies_what_changed_and_restarts(stubs: Path) -> None:
    run(stubs, "setup-compose.sh", *INSTALL, **SECRETS)
    secret = lines(CONFIG / "service.env")["GITLAB_WEBHOOK_SECRET"]
    (stubs / "log.jsonl").unlink()
    newer = IMAGE.replace("a" * 64, "b" * 64)
    done = run(stubs, "setup-compose.sh", "--upgrade", "--image", newer, AI_REVIEW_MODEL_API_KEY="sk-new")
    assert done.returncode == 0, done.stderr
    assert lines(CONFIG / ".env")["AI_REVIEW_IMAGE"] == newer
    env = lines(CONFIG / "service.env")
    assert (env["AI_REVIEW_MODEL_API_KEY"], env["GITLAB_API_TOKEN"], env["GITLAB_WEBHOOK_SECRET"]) == (
        "sk-new", "glpat-bot", secret
    )  # fmt: skip
    runs = [c["command"] for c in calls(stubs, "docker") if c["args"][0] == "run"]
    assert ["ai-review", "config", "validate", "/defaults.yaml"] in runs  # the edited file is checked first
    assert not any("init" in r for r in runs)  # and never replaced
    composed = [c["args"] for c in calls(stubs, "docker") if c["args"][0] == "compose"]
    assert any(a[-4:] == ["up", "-d", "--force-recreate", "--wait"] for a in composed)
    assert "gitlab.test" in (CONFIG / "setup.env").read_text()  # what --install was given is kept


def test_an_invalid_defaults_file_stops_the_upgrade_before_anything_changes(stubs: Path) -> None:
    run(stubs, "setup-compose.sh", *INSTALL, **SECRETS)
    (CONFIG / "defaults.yaml").write_text("version: 1\nmodel: {}\n")
    (stubs / "log.jsonl").unlink()
    done = run(stubs, "setup-compose.sh", "--upgrade")
    assert done.returncode == 2 and "defaults.yaml is not valid" in done.stderr
    assert not [c for c in calls(stubs, "docker") if c["args"][0] == "compose"]


def test_compose_uninstall_keeps_the_defaults_file(stubs: Path) -> None:
    run(stubs, "setup-compose.sh", *INSTALL, **SECRETS)
    done = run(stubs, "setup-compose.sh", "--uninstall")
    assert done.returncode == 0, done.stderr
    assert sorted(p.name for p in CONFIG.iterdir()) == ["defaults.yaml"]
    assert any(c["args"][-1] == "down" for c in calls(stubs, "docker") if c["args"][0] == "compose")


def test_help_and_bad_options(stubs: Path) -> None:
    helped = run(stubs, "setup-compose.sh", "--help")
    assert helped.returncode == 0 and "./setup-compose.sh --install" in helped.stdout
    assert run(stubs, "setup-compose.sh", "--install", "--upgrade").returncode == 2
    unknown = run(stubs, "setup-compose.sh", "--install", "--colour", "red")
    assert unknown.returncode == 2 and "unknown option --colour" in unknown.stderr
    assert "--aws-region" in run(stubs, "setup-aws.sh", "--help").stdout


# ── Kubernetes and AWS ───────────────────────────────────────────────────────

K8S = (*INSTALL, "--host", "ai-review.test", "--ingress-class", "nginx", "--env", "LOG_LEVEL=DEBUG")


def test_k8s_install_puts_the_secrets_in_a_secret_and_the_rest_in_values(stubs: Path) -> None:
    done = run(stubs, "setup-k8s.sh", *K8S, **SECRETS)
    assert done.returncode == 0, done.stderr
    secret = lines(stubs / "secret.env")
    assert (secret["GITLAB_API_TOKEN"], secret["AI_REVIEW_MODEL_API_KEY"]) == ("glpat-bot", "sk-key")
    (helm,) = calls(stubs, "helm")
    assert helm["args"][:4] == [
        "upgrade",
        "--install",
        "ai-review",
        str(REPO / "deploy" / "helm" / "ai-review"),
    ]
    values = yaml.safe_load(helm["files"][f"{CONFIG}/values.yaml"])
    assert values["image"] == {"repository": "registry.test/platform/ai-review", "tag": "",
                               "digest": "sha256:" + "a" * 64}  # fmt: skip
    assert (values["gitlabUrl"], values["existingSecret"], values["ingress"]["host"]) == (
        "https://gitlab.test", "ai-review-env", "ai-review.test"
    )  # fmt: skip
    assert values["extraEnv"] == [{"name": "LOG_LEVEL", "value": "DEBUG"}]
    assert helm["files"][f"defaults={CONFIG}/defaults.yaml"] == (CONFIG / "defaults.yaml").read_text()
    assert "glpat-bot" not in json.dumps(helm) and "glpat-bot" not in json.dumps(calls(stubs, "helm"))


def test_k8s_upgrade_keeps_the_secrets_it_is_not_given_and_restarts(stubs: Path) -> None:
    run(stubs, "setup-k8s.sh", *K8S, **SECRETS)
    done = run(stubs, "setup-k8s.sh", "--upgrade", GITLAB_API_TOKEN="glpat-new")
    assert done.returncode == 0, done.stderr
    secret = lines(stubs / "secret.env")
    assert (secret["GITLAB_API_TOKEN"], secret["AI_REVIEW_MODEL_API_KEY"]) == ("glpat-new", "sk-key")
    kubectl = [" ".join(c["args"]) for c in calls(stubs, "kubectl")]
    assert "-n ai-review rollout restart deployment/ai-review" in kubectl


def test_aws_install_stores_the_secrets_in_secrets_manager_and_the_service_reads_them(stubs: Path) -> None:
    aws = ("--aws-region", "eu-central-1", "--role-arn", "arn:aws:iam::1:role/r")
    done = run(stubs, "setup-aws.sh", *K8S, *aws, **SECRETS)
    assert done.returncode == 0, done.stderr
    stored = json.loads((stubs / "aws.json").read_text())
    assert (stored["GITLAB_API_TOKEN"], stored["AI_REVIEW_MODEL_API_KEY"]) == ("glpat-bot", "sk-key")
    defaults = yaml.safe_load((CONFIG / "defaults.yaml").read_bytes())
    assert defaults["secrets"] == {
        "provider": "aws", "aws": {"region": "eu-central-1", "secret_id": "ai-review/production"}
    }  # fmt: skip
    assert "secretsmanager.eu-central-1.amazonaws.com" in defaults["network"]["allowed_hosts"]  # it is called
    (helm,) = calls(stubs, "helm")
    values = yaml.safe_load(helm["files"][f"{CONFIG}/values.yaml"])
    assert values["existingSecret"] == "" and values["persistence"] == {"storageClass": "gp3"}
    assert values["serviceAccount"]["annotations"] == {"eks.amazonaws.com/role-arn": "arn:aws:iam::1:role/r"}
    assert not (stubs / "secret.env").exists()  # no Kubernetes Secret
    assert run(stubs, "setup-aws.sh", "--uninstall").returncode == 0
    assert not (stubs / "aws.json").exists() and (CONFIG / "defaults.yaml").exists()


# ── webhooks (gitlab-emu) ────────────────────────────────────────────────────


def test_the_webhooks_are_made_updated_and_removed_in_the_group(env: Harness, stubs: Path) -> None:
    mr = env.mr()
    group = mr.project.rsplit("/", 1)[0]
    hooks_url = f"/api/v4/projects/{mr.project_id}/hooks"

    def ours() -> list[dict[str, Any]]:
        found = httpx.get(f"{GITLAB}{hooks_url}", headers={"PRIVATE-TOKEN": OPS_TOKEN}, timeout=30).json()
        return [h for h in found if h["url"] == "https://ai-review.test/v1/gitlab-events"]

    options = ("--gitlab-url", GITLAB, "--service-url", "https://ai-review.test", "--webhook-group", group)
    installed = run(stubs, "setup-compose.sh", *INSTALL[:3], *INSTALL[5:], *options,
                    GITLAB_MAINTAINER_TOKEN=OPS_TOKEN, **SECRETS)  # fmt: skip
    assert installed.returncode == 0, installed.stderr
    assert f"{mr.project}: webhook added" in installed.stderr and len(ours()) == 1
    again = run(stubs, "setup-compose.sh", "--upgrade", GITLAB_MAINTAINER_TOKEN=OPS_TOKEN)
    assert f"{mr.project}: webhook updated" in again.stderr and len(ours()) == 1  # never twice
    removed = run(stubs, "setup-compose.sh", "--uninstall", GITLAB_MAINTAINER_TOKEN=OPS_TOKEN)
    assert f"{mr.project}: webhook removed" in removed.stderr and ours() == []


def test_the_webhook_group_typed_at_install_gets_its_webhooks(env: Harness, stubs: Path) -> None:
    mr = env.mr()
    group = mr.project.rsplit("/", 1)[0]
    options = ("--gitlab-url", GITLAB, "--service-url", "https://ai-review.test")
    done = in_terminal(stubs, "setup-compose.sh", *INSTALL[:3], *INSTALL[5:9], *options, answers=f"{group}\n",
                       GITLAB_MAINTAINER_TOKEN=OPS_TOKEN, **SECRETS)  # fmt: skip
    assert done.returncode == 0, done.stderr
    assert f"{mr.project}: webhook added" in done.stderr
    assert lines(CONFIG / "setup.env")["WEBHOOK_GROUP"] == f"'{group}'"
    run(stubs, "setup-compose.sh", "--uninstall", GITLAB_MAINTAINER_TOKEN=OPS_TOKEN)  # the webhook is removed
