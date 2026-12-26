"""The Tier 2 setup scripts (deploy/setup; user decision 2026-12-12): install, upgrade and uninstall on
Compose, Kubernetes and AWS, in the test container (root: /opt/ai-review is its own). Stand-ins for docker,
kubectl, helm, aws and sudo record every call; ``docker run`` runs its command here (the reviewer's own
``ai-review`` and ``python``), with the mounted paths mapped, so defaults.yaml is the real template and the
webhooks are made in gitlab-emu."""

import http.server
import json
import os
import re
import shutil
import stat
import subprocess
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, ClassVar

import httpx
import pytest
import yaml

from tests.functional.harness import DEV_TOKEN, GITLAB, GITLAB_CONTROL, OPS_TOKEN, Harness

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
    if os.environ.get("STUB_FAIL_ARG") in command: sys.exit(1)  # e.g. "validate": the image's command fails
    sys.exit(subprocess.run([mapped(a) for a in command], env=env).returncode)
images = json.loads(os.environ.get("STUB_IMAGES", "{}"))  # an image tag -> its RepoDigests
if name == "docker" and args[:1] == ["pull"]:
    log(); sys.exit(0 if args[-1] in images else 1)
if name == "docker" and args[:2] == ["image", "inspect"]:
    log()
    if args[-1] not in images: sys.exit(1)
    if "--format" in args: print("\n".join(images[args[-1]]))
    sys.exit(0)
if name == "docker":
    log()
    if args[:1] == [os.environ.get("STUB_FAIL")]: sys.exit(1)  # a docker command that fails by itself
    if os.environ.get("STUB_FAIL_ARG") in args: sys.exit(1)  # e.g. "exec": after compose up restarted it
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


# ── Tier 3, and moving between the tiers (user decision 2026-12-24) ──────────

OWNED = "t3grp"  # gitlab-emu: a group whose Owner is ops
TIER3_APP = ("--oauth-group", OWNED, "--agents", "claude-code")
TIER3 = ("--install", "--tier", "3", "--image", IMAGE, "--gitlab-url", GITLAB, *TIER3_APP,
         "--service-url", "https://ai-review.test")  # fmt: skip
OWNER = {"GITLAB_OWNER_TOKEN": OPS_TOKEN}  # the group Owner's own token, for its OAuth application
TIER2_ONLY = ("AI_REVIEW_MODEL_API_KEY", "GITLAB_WEBHOOK_SECRET", "GITLAB_READ_TOKEN")
CALLBACK = "http://localhost:33419/callback"  # Claude Code's, from the template's first callback port
INSTALL_EMU = (*INSTALL[:3], "--gitlab-url", GITLAB, *INSTALL[5:])  # Tier 2, with gitlab-emu


@pytest.fixture
def owned(env: Harness) -> Harness:
    env.gitlab.post("/_emu/group-owners", json={"group": OWNED, "username": "ops"}).raise_for_status()
    return env


def apps(group: str = OWNED) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = httpx.get(f"{GITLAB_CONTROL}/_emu/group-apps/{group}", timeout=30).json()
    return found


def client_id() -> str:
    found: str = yaml.safe_load((CONFIG / "defaults.yaml").read_bytes())["local_reviews"]["mcp"][
        "gitlab_client_id"
    ]
    return found


def test_f_t3_inst_compose_install_of_tier_3_writes_its_settings_secrets_and_oauth_application(
    owned: Harness, stubs: Path
) -> None:
    done = run(stubs, "setup-compose.sh", *TIER3, GITLAB_API_TOKEN="glpat-bot", **OWNER)
    assert done.returncode == 0, done.stderr
    (app,) = apps()
    assert (app["name"], app["scopes"], app["confidential"]) == (
        "AI Review (ai-review.test)",
        ["read_user"],
        False,
    )
    assert app["callback_url"].splitlines() == [
        f"http://{host}:{port}/callback"
        for host in ("localhost", "127.0.0.1")
        for port in (33419, 33420, 33421)
    ]  # Claude Code's only: the agents named
    assert (
        'configured the GitLab OAuth application "AI Review (ai-review.test)" in the group t3grp, for '
        "Claude Code" in done.stderr
    )
    assert CALLBACK not in done.stderr and "Application ID" not in done.stderr  # nothing to copy or type
    defaults = yaml.safe_load((CONFIG / "defaults.yaml").read_bytes())
    assert "model" not in defaults and client_id() == app["application_id"]
    env = lines(CONFIG / "service.env")
    assert env["GITLAB_API_TOKEN"] == "glpat-bot" and len(env["AI_REVIEW_SIGNING_KEY"]) == 64  # generated
    assert not set(TIER2_ONLY) & set(env) and "GITLAB_OWNER_TOKEN" not in env  # never stored
    assert lines(CONFIG / ".env")["AI_REVIEW_MEM_LIMIT"] == "1g"  # Tier 3 reviews nothing itself
    saved = lines(CONFIG / "setup.env")
    assert (saved["TIER"], saved["OAUTH_GROUP"], saved["AGENTS"]) == ("'3'", "'t3grp'", "'claude-code'")
    assert OPS_TOKEN not in (CONFIG / "setup.env").read_text()
    assert "webhooks" not in done.stderr  # Tier 3 has none, and none is asked for

    removed = run(stubs, "setup-compose.sh", "--uninstall", **OWNER)
    assert removed.returncode == 0, removed.stderr
    assert apps() == [] and "removed the GitLab OAuth application of the group t3grp" in removed.stderr


def test_f_t3_inst_tier_3_refuses_what_it_cannot_configure(owned: Harness, stubs: Path) -> None:
    grouped = run(stubs, "setup-compose.sh", *TIER3, "--webhook-group", "g", GITLAB_API_TOKEN="t", **OWNER)
    assert grouped.returncode == 2 and "--webhook-group is for Tier 2" in grouped.stderr
    wrong = run(stubs, "setup-compose.sh", *INSTALL, "--tier", "4", **SECRETS)
    assert wrong.returncode == 2 and "--tier is 2 or 3" in wrong.stderr
    no_agents = run(stubs, "setup-compose.sh", *TIER3[:9], *TIER3[11:], GITLAB_API_TOKEN="t", **OWNER)
    assert (
        no_agents.returncode == 2
        and "--agents is required in Tier 3: claude-code,openai-codex," in no_agents.stderr
    )
    unknown = run(
        stubs, "setup-compose.sh", *TIER3[:10], "claude-code,nope", *TIER3[11:], GITLAB_API_TOKEN="t", **OWNER
    )
    assert unknown.returncode == 2 and "nope is not an agent the setup script knows" in unknown.stderr
    no_group = run(stubs, "setup-compose.sh", *TIER3[:7], *TIER3[9:], GITLAB_API_TOKEN="t", **OWNER)
    assert no_group.returncode == 2 and "--oauth-group is required in Tier 3" in no_group.stderr
    not_owner = run(stubs, "setup-compose.sh", *TIER3, GITLAB_API_TOKEN="t", GITLAB_OWNER_TOKEN=DEV_TOKEN)
    assert not_owner.returncode == 2, not_owner.stderr
    assert "GITLAB_OWNER_TOKEN's user is not an Owner of the group t3grp (403)" in not_owner.stderr
    assert apps() == [] and not (CONFIG / "defaults.yaml").exists() and not (CONFIG / "setup.env").exists()


def test_f_t3_inst_without_agents_the_script_lists_them_and_asks(owned: Harness, stubs: Path) -> None:
    done = in_terminal(stubs, "setup-compose.sh", *TIER3[:9], *TIER3[11:], answers="claude-code, cursor\n",
                       GITLAB_API_TOKEN="glpat-bot", **OWNER)  # fmt: skip
    assert done.returncode == 0, done.stderr
    assert "The coding agents your developers use (--agents, comma-separated):" in done.stderr
    assert re.search(r"^  claude-code +Claude Code$", done.stderr, re.MULTILINE)
    assert "jetbrains-ai-assistant" not in done.stderr  # only the agents with a pack
    (app,) = apps()
    assert (
        CALLBACK in app["callback_url"] and "http://localhost:8787/callback" in app["callback_url"]
    )  # Cursor's
    assert "for Claude Code, Cursor" in done.stderr
    assert lines(CONFIG / "setup.env")["AGENTS"] == "'claude-code cursor'"
    listed = run(stubs, "setup-compose.sh", "--agent-pack", "list")
    assert listed.stdout.splitlines() == [
        "claude-code      Claude Code", "cursor           Cursor (Grok Build desktop app)"
    ]  # fmt: skip


def test_f_t3_inst_upgrade_makes_the_application_anew_only_when_its_callbacks_change(
    owned: Harness, stubs: Path
) -> None:
    run(stubs, "setup-compose.sh", *TIER3, GITLAB_API_TOKEN="glpat-bot", **OWNER)
    (first,) = apps()
    same = run(stubs, "setup-compose.sh", "--upgrade")  # no owner token needed: nothing to change
    assert same.returncode == 0, same.stderr
    assert apps() == [first] and client_id() == first["application_id"] and "configured" not in same.stderr

    edited = re.sub(r"callback_ports: \[[^]]*\]", "callback_ports: [40001, 40002]",
                    (CONFIG / "defaults.yaml").read_text())  # fmt: skip
    (CONFIG / "defaults.yaml").write_text(edited)
    ports = run(stubs, "setup-compose.sh", "--upgrade", **OWNER)
    assert ports.returncode == 0, ports.stderr
    (second,) = apps()  # GitLab cannot change an application's callbacks: a new one replaces it
    assert second["id"] != first["id"] and "http://localhost:40001/callback" in second["callback_url"]
    assert client_id() == second["application_id"]
    assert "its Application ID is new: write the agent packs of your projects again" in ports.stderr

    more = run(stubs, "setup-compose.sh", "--upgrade", "--agents", "claude-code,cursor", **OWNER)
    assert more.returncode == 0, more.stderr
    (third,) = apps()
    assert (
        "http://localhost:8787/callback" in third["callback_url"] and client_id() == third["application_id"]
    )


def test_f_t3_inst_a_changed_oauth_group_moves_the_application(owned: Harness, stubs: Path) -> None:
    """The review of the Tier 3 MR, 2026-12-25: a new --oauth-group was saved, but the application stayed in
    the old group, so an uninstall looked in the new one and left it behind."""
    owned.gitlab.post("/_emu/group-owners", json={"group": "t3new", "username": "ops"}).raise_for_status()
    run(stubs, "setup-compose.sh", *TIER3, GITLAB_API_TOKEN="glpat-bot", **OWNER)
    moved = run(stubs, "setup-compose.sh", "--upgrade", "--oauth-group", "t3new", **OWNER)
    assert moved.returncode == 0, moved.stderr
    (app,) = apps("t3new")
    assert apps() == [] and client_id() == app["application_id"]
    assert "in the group t3new" in moved.stderr
    removed = run(stubs, "setup-compose.sh", "--uninstall", **OWNER)
    assert removed.returncode == 0, removed.stderr
    assert apps("t3new") == [] and apps() == []


def _edit_ports() -> None:
    edited = re.sub(r"callback_ports: \[[^]]*\]", "callback_ports: [40001, 40002]",
                    (CONFIG / "defaults.yaml").read_text())  # fmt: skip
    (CONFIG / "defaults.yaml").write_text(edited)


def test_f_t3_inst_a_run_that_stops_before_the_service_is_changed_deletes_the_new_application(
    owned: Harness, stubs: Path
) -> None:
    """The review of the Tier 3 MR, 2026-12-25: the application in use was deleted before the new one was
    made. The new one is made first; a run that stops before the platform step deletes it again."""
    stopped = run(stubs, "setup-compose.sh", *TIER3, **OWNER)  # no GITLAB_API_TOKEN, no terminal
    assert stopped.returncode == 2 and "GITLAB_API_TOKEN is required" in stopped.stderr
    assert apps() == []


def test_f_t3_inst_a_run_that_stops_after_the_service_was_changed_keeps_the_new_application(
    owned: Harness, stubs: Path
) -> None:
    """The review of the Tier 3 MR, 2026-12-25: a failure after the restart deleted the new application that
    the restarted service already used, so nobody could sign in. Once the platform step has begun, the new
    one stays, setup.env records it and the old one to remove, and the next --upgrade removes the old one."""
    run(stubs, "setup-compose.sh", *TIER3, GITLAB_API_TOKEN="glpat-bot", **OWNER)
    (first,) = apps()
    _edit_ports()
    broken = run(stubs, "setup-compose.sh", "--upgrade", STUB_FAIL_ARG="exec", **OWNER)
    assert broken.returncode != 0
    second = next(a for a in apps() if a["id"] != first["id"])
    assert {a["id"] for a in apps()} == {first["id"], second["id"]}
    assert client_id() == second["application_id"]  # what the restarted service uses
    assert "run --upgrade again" in broken.stderr
    fixed = run(stubs, "setup-compose.sh", "--upgrade", **OWNER)
    assert fixed.returncode == 0, fixed.stderr
    assert apps() == [second] and client_id() == second["application_id"]


def test_f_t3_inst_old_applications_still_to_remove_are_all_kept_until_removed(
    owned: Harness, stubs: Path
) -> None:
    """The review of the Tier 3 MR, 2026-12-25: a second change of the callbacks after a stopped upgrade
    forgot the oldest application to remove, which stayed in the group for good."""
    run(stubs, "setup-compose.sh", *TIER3, GITLAB_API_TOKEN="glpat-bot", **OWNER)
    _edit_ports()
    assert run(stubs, "setup-compose.sh", "--upgrade", STUB_FAIL_ARG="exec", **OWNER).returncode != 0
    edited = re.sub(r"callback_ports: \[[^]]*\]", "callback_ports: [40011, 40012]",
                    (CONFIG / "defaults.yaml").read_text())  # fmt: skip
    (CONFIG / "defaults.yaml").write_text(edited)
    assert run(stubs, "setup-compose.sh", "--upgrade", STUB_FAIL_ARG="exec", **OWNER).returncode != 0
    assert len(apps()) == 3
    fixed = run(stubs, "setup-compose.sh", "--upgrade", **OWNER)
    assert fixed.returncode == 0, fixed.stderr
    (last,) = apps()
    assert client_id() == last["application_id"] and "http://localhost:40011/callback" in last["callback_url"]


def test_f_t3_inst_an_upgrade_without_the_owner_token_still_finishes_and_leaves_the_removal_for_later(
    owned: Harness, stubs: Path
) -> None:
    """The review of the Tier 3 MR, 2026-12-25: with an old application still to remove, an upgrade without
    GITLAB_OWNER_TOKEN restarted the service and then stopped, so the new image was not recorded."""
    run(stubs, "setup-compose.sh", *TIER3, GITLAB_API_TOKEN="glpat-bot", **OWNER)
    _edit_ports()
    assert run(stubs, "setup-compose.sh", "--upgrade", STUB_FAIL_ARG="exec", **OWNER).returncode != 0
    newer = IMAGE.replace("a" * 64, "b" * 64)
    plain = run(stubs, "setup-compose.sh", "--upgrade", "--image", newer)  # no owner token, no terminal
    assert plain.returncode == 0, plain.stderr
    assert "GITLAB_OWNER_TOKEN" in plain.stderr and len(apps()) == 2  # told, and left for later
    assert lines(CONFIG / "setup.env")["IMAGE"] == f"'{newer}'"
    typed = in_terminal(stubs, "setup-compose.sh", "--upgrade", answers="\n")  # the token not typed
    assert typed.returncode == 0, typed.stderr  # 2026-12-26: it stopped after the restart
    assert "GITLAB_OWNER_TOKEN" in typed.stderr and len(apps()) == 2
    later = run(stubs, "setup-compose.sh", "--upgrade", **OWNER)
    assert later.returncode == 0, later.stderr
    assert len(apps()) == 1


def _stopped_move(owned: Harness, stubs: Path) -> Callable[[], list[dict[str, Any]]]:
    """A Tier 2 installation with its comment webhooks, its defaults.yaml edited, and a move to Tier 3 that
    stopped after the restart; the webhooks of the service in the MR's project."""
    mr = owned.mr()
    group = mr.project.rsplit("/", 1)[0]
    hooks_url = f"/api/v4/projects/{mr.project_id}/hooks"

    def ours() -> list[dict[str, Any]]:
        found = httpx.get(f"{GITLAB}{hooks_url}", headers={"PRIVATE-TOKEN": OPS_TOKEN}, timeout=30).json()
        return [h for h in found if h["url"] == "https://ai-review.test/v1/gitlab-events"]

    options = ("--gitlab-url", GITLAB, "--service-url", "https://ai-review.test", "--webhook-group", group)
    tier2 = run(stubs, "setup-compose.sh", *INSTALL[:3], *INSTALL[5:9], *options,
                GITLAB_MAINTAINER_TOKEN=OPS_TOKEN, GITLAB_READ_TOKEN="glpat-read", **SECRETS)  # fmt: skip
    assert tier2.returncode == 0 and len(ours()) == 1, tier2.stderr
    (CONFIG / "defaults.yaml").write_text(
        (CONFIG / "defaults.yaml").read_text().replace("gpt-x", "gpt-edited")
    )
    stopped = run(stubs, "setup-compose.sh", "--upgrade", "--tier", "3", *TIER3_APP,
                  GITLAB_MAINTAINER_TOKEN=OPS_TOKEN, STUB_FAIL_ARG="exec", **OWNER)  # fmt: skip
    assert stopped.returncode != 0 and "run --upgrade again" in stopped.stderr
    return ours


def test_f_t3_inst_a_move_to_tier_3_that_stopped_after_the_restart_is_finished_by_the_next_upgrade(
    owned: Harness, stubs: Path
) -> None:
    """The review of the Tier 3 MR, 2026-12-25: the stopped move was recorded as done, so --upgrade again
    skipped the rest of it: Tier 2's webhooks stayed."""
    ours = _stopped_move(owned, stubs)
    again = run(stubs, "setup-compose.sh", "--upgrade", GITLAB_MAINTAINER_TOKEN=OPS_TOKEN, **OWNER)
    assert again.returncode == 0, again.stderr
    assert "finishing the move from Tier 2 to Tier 3" in again.stderr
    assert ours() == [] and lines(CONFIG / "setup.env")["TIER"] == "'3'"
    assert "gpt-edited" in (CONFIG / "defaults.yaml.bak").read_text()  # the Tier 2 settings, still kept
    (app,) = apps()
    assert client_id() == app["application_id"]
    env3 = lines(CONFIG / "service.env")
    assert len(env3["AI_REVIEW_SIGNING_KEY"]) == 64 and not set(TIER2_ONLY) & set(env3)


def test_f_t3_inst_a_stopped_move_still_lets_the_installation_be_checked_used_and_uninstalled(
    owned: Harness, stubs: Path, tmp_path: Path
) -> None:
    """The next review of the Tier 3 MR, 2026-12-26: after a stopped move, --verify, --agent-pack and
    --uninstall were refused, naming the tier the move came from. They work on the tier the move installed,
    and say that the move is not finished."""
    ours = _stopped_move(owned, stubs)
    listed = run(stubs, "setup-compose.sh", "--agent-pack", "list")
    assert listed.returncode == 0, listed.stderr
    assert listed.stdout == "claude-code      Claude Code\n"
    assert "the move from Tier 2 to Tier 3 is not finished: --upgrade finishes it" in listed.stderr
    pack = run(stubs, "setup-compose.sh", "--agent-pack", "claude-code", "--project", str(tmp_path))
    assert pack.returncode == 0, pack.stderr
    gone = run(stubs, "setup-compose.sh", "--uninstall", GITLAB_MAINTAINER_TOKEN=OPS_TOKEN, **OWNER)
    assert gone.returncode == 0, gone.stderr
    assert apps() == [] and ours() == [] and not (CONFIG / "setup.env").exists()


def test_f_t3_inst_a_stopped_move_to_tier_3_can_go_back_to_tier_2(owned: Harness, stubs: Path) -> None:
    """The next review of the Tier 3 MR, 2026-12-26: after a stopped move to Tier 3, --upgrade --tier 2
    stopped on the Tier 3 defaults.yaml. Going back is a move from what the stopped one installed: the
    operator's Tier 2 settings return from defaults.yaml.bak, the OAuth application goes, Tier 2's secrets
    and webhooks come back."""
    ours = _stopped_move(owned, stubs)
    back = run(stubs, "setup-compose.sh", "--upgrade", "--tier", "2", GITLAB_MAINTAINER_TOKEN=OPS_TOKEN,
               AI_REVIEW_MODEL_API_KEY="sk-key", **OWNER)  # fmt: skip
    assert back.returncode == 0, back.stderr
    assert "going back from the stopped move: Tier 3 to Tier 2" in back.stderr
    assert "gpt-edited" in (CONFIG / "defaults.yaml").read_text()  # the operator's own Tier 2 settings
    assert "local_reviews:" in (CONFIG / "defaults.yaml.bak").read_text()
    settings = lines(CONFIG / "setup.env")
    assert settings["TIER"] == "'2'" and settings["MOVE_FROM"] == "''" and settings["OAUTH_APP"] == "''"
    assert apps() == [] and len(ours()) == 1
    env2 = lines(CONFIG / "service.env")
    assert env2["AI_REVIEW_MODEL_API_KEY"] == "sk-key" and "GITLAB_WEBHOOK_SECRET" in env2
    assert "AI_REVIEW_SIGNING_KEY" not in env2


def test_f_t3_inst_going_back_that_stopped_can_be_run_again(owned: Harness, stubs: Path) -> None:
    """The next review of the Tier 3 MR, 2026-12-26: going back swapped defaults.yaml and its .bak on every
    run, so a second run after one that stopped put the Tier 3 file back in place and stopped on it."""
    ours = _stopped_move(owned, stubs)
    back = ("--upgrade", "--tier", "2")
    tokens = {"GITLAB_MAINTAINER_TOKEN": OPS_TOKEN, "AI_REVIEW_MODEL_API_KEY": "sk-key", **OWNER}
    stopped = run(stubs, "setup-compose.sh", *back, STUB_FAIL_ARG="validate", **tokens)  # before the restart
    assert stopped.returncode != 0
    again = run(stubs, "setup-compose.sh", *back, **tokens)
    assert again.returncode == 0, again.stderr
    assert "gpt-edited" in (CONFIG / "defaults.yaml").read_text()
    assert "local_reviews:" in (CONFIG / "defaults.yaml.bak").read_text()
    assert lines(CONFIG / "setup.env")["TIER"] == "'2'" and apps() == [] and len(ours()) == 1


TO_TIER2 = ("--upgrade", "--tier", "2", "--adapter", "openai", "--model", "gpt-x")
NOTE = "# the operator's own Tier 3 note\n"


def _tier3_with_note(stubs: Path) -> None:
    installed = run(stubs, "setup-compose.sh", *TIER3, GITLAB_API_TOKEN="glpat-bot", **OWNER)
    assert installed.returncode == 0, installed.stderr
    (CONFIG / "defaults.yaml").write_text((CONFIG / "defaults.yaml").read_text() + NOTE)


def test_f_t3_inst_a_move_to_tier_2_needs_the_owner_token_before_anything_changes(
    owned: Harness, stubs: Path
) -> None:
    """The review of these fixes, 2026-12-26: without GITLAB_OWNER_TOKEN a move to Tier 2 restarted the
    service as Tier 2 and only then stopped, unrecorded, so a second run overwrote the Tier 3 settings in
    defaults.yaml.bak. The token is asked for before anything changes."""
    _tier3_with_note(stubs)
    (app,) = apps()
    before = len(calls(stubs, "docker"))
    stopped = run(stubs, "setup-compose.sh", *TO_TIER2, AI_REVIEW_MODEL_API_KEY="sk-key")
    assert stopped.returncode == 2 and "GITLAB_OWNER_TOKEN is required" in stopped.stderr
    assert NOTE in (CONFIG / "defaults.yaml").read_text() and not (CONFIG / "defaults.yaml.bak").exists()
    assert lines(CONFIG / "setup.env")["TIER"] == "'3'" and apps() == [app]
    assert not any("up" in c["args"] for c in calls(stubs, "docker")[before:])  # no restart


@pytest.mark.parametrize("then", ["finish", "go-back"])
def test_f_t3_inst_a_move_to_tier_2_that_stopped_after_the_restart_is_recorded(
    owned: Harness, stubs: Path, then: str
) -> None:
    """The review of these fixes, 2026-12-26: a stopped move was recorded only when the run made an OAuth
    application, which a move to Tier 2 never does. It is recorded before the restart: --upgrade finishes
    it, --upgrade --tier 3 goes back with the operator's Tier 3 settings and the same application."""
    _tier3_with_note(stubs)
    (app,) = apps()
    stopped = run(stubs, "setup-compose.sh", *TO_TIER2, AI_REVIEW_MODEL_API_KEY="sk-key",
                  STUB_FAIL_ARG="exec", **OWNER)  # fmt: skip
    assert stopped.returncode != 0 and "run --upgrade again to finish the move to Tier 2" in stopped.stderr
    settings = lines(CONFIG / "setup.env")
    assert settings["TIER"] == "'2'" and settings["MOVE_FROM"] == "'3'"
    if then == "finish":
        done = run(stubs, "setup-compose.sh", *TO_TIER2, AI_REVIEW_MODEL_API_KEY="sk-key", **OWNER)
        assert done.returncode == 0, done.stderr
        assert "finishing the move from Tier 3 to Tier 2" in done.stderr
        assert "--adapter and --model are not used" in done.stderr  # the Tier 2 file is in place already
        assert NOTE in (CONFIG / "defaults.yaml.bak").read_text() and apps() == []
        assert lines(CONFIG / "setup.env")["TIER"] == "'2'"
    else:
        done = run(stubs, "setup-compose.sh", "--upgrade", "--tier", "3", **OWNER)
        assert done.returncode == 0, done.stderr
        assert "going back from the stopped move: Tier 2 to Tier 3" in done.stderr
        assert NOTE in (CONFIG / "defaults.yaml").read_text() and apps() == [app]
        assert client_id() == app["application_id"] and lines(CONFIG / "setup.env")["TIER"] == "'3'"


def test_f_t3_inst_going_back_that_stopped_before_the_restart_still_lets_upgrade_finish_the_move(
    owned: Harness, stubs: Path
) -> None:
    """The review of these fixes, 2026-12-26: going back swapped the settings files and stopped; --upgrade,
    which the script then advised, resumed the move to Tier 3 on the Tier 2 file and stopped on it."""
    ours = _stopped_move(owned, stubs)
    tokens = {"GITLAB_MAINTAINER_TOKEN": OPS_TOKEN, "AI_REVIEW_MODEL_API_KEY": "sk-key", **OWNER}
    back = run(stubs, "setup-compose.sh", "--upgrade", "--tier", "2", STUB_FAIL_ARG="validate", **tokens)
    assert back.returncode != 0
    done = run(stubs, "setup-compose.sh", "--upgrade", **tokens)
    assert done.returncode == 0, done.stderr
    assert "local_reviews:" in (CONFIG / "defaults.yaml").read_text()
    assert "gpt-edited" in (CONFIG / "defaults.yaml.bak").read_text()
    assert lines(CONFIG / "setup.env")["TIER"] == "'3'" and ours() == [] and len(apps()) == 1


def test_f_t3_inst_an_uninstall_with_applications_to_remove_needs_the_owner_token(stubs: Path) -> None:
    """The review of these fixes, 2026-12-26: an uninstall on a terminal, the owner token left empty, only
    warned that an upgrade would remove the applications still to remove, then deleted setup.env, which
    alone remembered them."""
    run(stubs, "setup-compose.sh", *INSTALL, **SECRETS)
    with (CONFIG / "setup.env").open("a") as settings:
        settings.write("RETIRE_APPS='999:grp'\n")
    stopped = in_terminal(stubs, "setup-compose.sh", "--uninstall", answers="\n")
    assert stopped.returncode == 2 and "GITLAB_OWNER_TOKEN is required" in stopped.stderr
    assert "999:grp" in (CONFIG / "setup.env").read_text()


def test_f_t3_inst_an_uninstall_without_the_owner_token_changes_nothing(owned: Harness, stubs: Path) -> None:
    """The review of 2026-12-26: an uninstall that stopped for want of GITLAB_OWNER_TOKEN had removed the
    comment webhooks already, so the service that kept running no longer got comments."""
    mr = owned.mr()
    group = mr.project.rsplit("/", 1)[0]
    hooks_url = f"{GITLAB}/api/v4/projects/{mr.project_id}/hooks"

    def ours() -> list[dict[str, Any]]:
        found = httpx.get(hooks_url, headers={"PRIVATE-TOKEN": OPS_TOKEN}, timeout=30).json()
        return [h for h in found if h["url"] == "https://ai-review.test/v1/gitlab-events"]

    options = ("--gitlab-url", GITLAB, "--service-url", "https://ai-review.test", "--webhook-group", group)
    run(stubs, "setup-compose.sh", *INSTALL[:3], *INSTALL[5:9], *options, GITLAB_MAINTAINER_TOKEN=OPS_TOKEN,
        **SECRETS)  # fmt: skip
    with (CONFIG / "setup.env").open("a") as settings:
        settings.write(f"RETIRE_APPS='999:{OWNED}'\n")
    stopped = run(stubs, "setup-compose.sh", "--uninstall", GITLAB_MAINTAINER_TOKEN=OPS_TOKEN)
    assert stopped.returncode == 2 and "GITLAB_OWNER_TOKEN is required" in stopped.stderr
    assert len(ours()) == 1 and (CONFIG / "setup.env").exists()


def test_f_t3_inst_an_uninstall_keeps_setup_env_while_an_application_is_left_to_remove(
    owned: Harness, stubs: Path
) -> None:
    """The review of 2026-12-26: when GitLab refused to delete a replaced application, the uninstall only
    warned, then deleted setup.env, which alone remembered it; then, fixed, it stopped but had deleted the
    application the running service uses first. It stops before anything else changes: the application in
    use, the service and setup.env stay."""
    run(stubs, "setup-compose.sh", *TIER3, GITLAB_API_TOKEN="glpat-bot", **OWNER)
    (app,) = apps()
    other = owned.mr().project.rsplit("/", 1)[0]  # a group whose Owner ops is not: GitLab refuses
    with (CONFIG / "setup.env").open("a") as settings:
        settings.write(f"RETIRE_APPS='999:{other}'\n")
    before = len(calls(stubs, "docker"))
    stopped = run(stubs, "setup-compose.sh", "--uninstall", **OWNER)
    assert stopped.returncode == 2, stopped.stderr
    assert "run --uninstall again" in stopped.stderr
    assert f"999:{other}" in lines(CONFIG / "setup.env")["RETIRE_APPS"]
    assert apps() == [app] and client_id() == app["application_id"]  # the one the service uses
    assert not any("down" in c["args"] for c in calls(stubs, "docker")[before:])  # the service still runs


def test_f_t3_inst_an_uninstall_removes_the_application_in_use_only_once_the_service_is_gone(
    owned: Harness, stubs: Path
) -> None:
    """The review of 2026-12-26: the application in use is removed last, after the service; one GitLab
    refuses then stops the uninstall with setup.env kept, and --uninstall again finishes it."""
    run(stubs, "setup-compose.sh", *TIER3, GITLAB_API_TOKEN="glpat-bot", **OWNER)
    (app,) = apps()
    other = owned.mr().project.rsplit("/", 1)[0]
    settings = (CONFIG / "setup.env").read_text()
    (CONFIG / "setup.env").write_text(
        settings.replace(f"OAUTH_APP_GROUP='{OWNED}'", f"OAUTH_APP_GROUP='{other}'")
    )
    stopped = run(stubs, "setup-compose.sh", "--uninstall", **OWNER)
    assert stopped.returncode == 2 and "run --uninstall again" in stopped.stderr, stopped.stderr
    downs = [c for c in calls(stubs, "docker") if "down" in c["args"]]
    assert len(downs) == 1 and apps() == [app] and (CONFIG / "setup.env").exists()  # the service first
    (CONFIG / "setup.env").write_text(settings)  # the operator fixed the group
    again = run(stubs, "setup-compose.sh", "--uninstall", **OWNER)
    assert again.returncode == 0, again.stderr
    assert apps() == [] and not (CONFIG / "setup.env").exists()


class _Service(http.server.BaseHTTPRequestHandler):
    """The service's two answers that --verify reads; the test sets them."""

    answers: ClassVar[dict[str, Any]] = {}

    def do_GET(self) -> None:
        body = json.dumps(self.answers[self.path]).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_: Any) -> None:
        pass


@pytest.fixture
def service() -> Iterator[str]:
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Service)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_address[1]}"
    _Service.answers = {
        "/readyz": {"status": "ready"},
        "/.well-known/oauth-protected-resource/mcp": {
            "resource": f"{url}/mcp", "authorization_servers": [GITLAB],
        },
    }  # fmt: skip
    yield url
    server.shutdown()
    thread.join()
    server.server_close()


def test_f_t3_inst_verify_checks_readiness_and_where_the_agents_sign_in(
    owned: Harness, stubs: Path, service: str
) -> None:
    installed = run(stubs, "setup-compose.sh", *TIER3[:-1], service, "--env", "AI_REVIEW_ALLOW_PLAIN_HTTP=1",
                    GITLAB_API_TOKEN="glpat-bot", **OWNER)  # fmt: skip
    assert installed.returncode == 0, installed.stderr
    assert installed.stderr.count("a test installation: plain HTTP is accepted") == 1
    assert "tests only, never production" not in installed.stderr  # the image's own warning is not repeated
    done = run(stubs, "setup-compose.sh", "--verify")
    assert done.returncode == 0, done.stderr
    assert "/readyz: ready" in done.stderr and f"sign in with GitLab at {GITLAB}" in done.stderr

    public = (
        (CONFIG / "defaults.yaml")
        .read_text()
        .replace("# gitlab_public_url: https://gitlab.example.com", "gitlab_public_url: https://public.test")
    )
    (CONFIG / "defaults.yaml").write_text(public)
    wrong = run(stubs, "setup-compose.sh", "--verify")  # the service still names the other address
    assert wrong.returncode == 2, wrong.stderr
    assert f"the agents sign in at {GITLAB}, not at https://public.test" in wrong.stderr
    assert "does not answer as it should" in wrong.stderr

    _Service.answers["/readyz"] = {"status": "not ready"}
    assert "not ready" in run(stubs, "setup-compose.sh", "--verify").stderr


def test_f_t3_inst_verify_of_tier_2_checks_readiness_only(stubs: Path, service: str) -> None:
    run(stubs, "setup-compose.sh", *INSTALL[:-1], service, **SECRETS)
    del _Service.answers["/.well-known/oauth-protected-resource/mcp"]
    done = run(stubs, "setup-compose.sh", "--verify")
    assert done.returncode == 0 and "/readyz: ready" in done.stderr, done.stderr


def test_f_t3_inst_verify_and_agent_pack_need_an_installation(stubs: Path) -> None:
    for action in (("--verify",), ("--agent-pack", "claude-code")):
        done = run(stubs, "setup-compose.sh", *action)
        assert done.returncode == 2 and "run --install first" in done.stderr


def test_f_t3_inst_agent_pack_writes_the_installation_s_values_into_the_project(
    owned: Harness, stubs: Path, tmp_path: Path
) -> None:
    run(stubs, "setup-compose.sh", *TIER3, GITLAB_API_TOKEN="glpat-bot", **OWNER)
    project = tmp_path / "project"
    project.mkdir()
    pack = ("--agent-pack", "claude-code", "--project", str(project), "--approval")
    done = run(stubs, "setup-compose.sh", *pack)
    assert done.returncode == 0, done.stderr
    entry = json.loads((project / ".mcp.json").read_text())["mcpServers"]["ai-review"]
    assert entry["url"].startswith("https://ai-review.test") and entry["oauth"]["clientId"] == client_id()
    assert (project / ".claude" / "skills" / "ai-review" / "SKILL.md").is_file()
    assert (project / ".claude" / "settings.json").is_file()  # --approval
    listed = run(stubs, "setup-compose.sh", "--agent-pack", "list")
    assert listed.returncode == 0, listed.stderr
    assert listed.stdout == "claude-code      Claude Code\n" and "done:" not in listed.stderr  # only the list
    unplaced = run(stubs, "setup-compose.sh", "--agent-pack", "claude-code")
    assert unplaced.returncode == 2 and "--agent-pack needs --project" in unplaced.stderr
    other = run(stubs, "setup-compose.sh", "--agent-pack", "cursor", "--project", str(project))
    assert other.returncode == 2, other.stderr
    assert (
        "cursor is not an agent of this installation (claude-code): add it with "
        "--upgrade --agents claude-code,cursor" in other.stderr
    )


def test_f_t3_inst_agent_packs_are_for_tier_3(stubs: Path, tmp_path: Path) -> None:
    run(stubs, "setup-compose.sh", *INSTALL, **SECRETS)
    done = run(stubs, "setup-compose.sh", "--agent-pack", "claude-code", "--project", str(tmp_path))
    assert done.returncode == 2 and "agent packs are for Tier 3; this installation is Tier 2" in done.stderr


def test_f_t3_inst_without_tier_the_first_install_is_tier_2_and_an_upgrade_keeps_the_tier(
    owned: Harness, stubs: Path
) -> None:
    run(stubs, "setup-compose.sh", *INSTALL_EMU, **SECRETS)
    assert lines(CONFIG / "setup.env")["TIER"] == "'2'"
    moved = run(stubs, "setup-compose.sh", "--upgrade", "--tier", "3", *TIER3_APP, **OWNER)
    assert moved.returncode == 0, moved.stderr
    kept = run(stubs, "setup-compose.sh", "--upgrade")  # no --tier: Tier 3 stays, its file is not rewritten
    assert kept.returncode == 0, kept.stderr
    assert "moving" not in kept.stderr and lines(CONFIG / "setup.env")["TIER"] == "'3'"
    key = lines(CONFIG / "service.env")["AI_REVIEW_SIGNING_KEY"]
    again = run(stubs, "setup-compose.sh", *INSTALL_EMU, **SECRETS)  # a tier changes only with --upgrade
    assert again.returncode == 0, again.stderr  # no --tier: the installed one, 3 — its file kept
    assert lines(CONFIG / "service.env")["AI_REVIEW_SIGNING_KEY"] == key  # never made anew while it is stored
    assert len(apps()) == 1  # the application of the kept file stays
    other = run(stubs, "setup-compose.sh", *INSTALL, "--tier", "2", **SECRETS)
    assert other.returncode == 2 and "change the tier with --upgrade --tier 2" in other.stderr


def test_f_t3_inst_a_setup_from_before_the_tiers_is_tier_2(stubs: Path) -> None:
    run(stubs, "setup-compose.sh", *INSTALL, **SECRETS)
    saved = (CONFIG / "setup.env").read_text().replace("TIER='2'\n", "")
    (CONFIG / "setup.env").write_text(saved)
    done = run(stubs, "setup-compose.sh", "--upgrade")
    assert done.returncode == 0 and "moving" not in done.stderr, done.stderr


def test_f_t3_inst_a_settings_file_of_the_other_tier_stops_the_upgrade(owned: Harness, stubs: Path) -> None:
    run(stubs, "setup-compose.sh", *TIER3, GITLAB_API_TOKEN="glpat-bot", **OWNER)
    shutil.copy(CONFIG / "defaults.yaml", CONFIG / "tier3.yaml")
    run(
        stubs,
        "setup-compose.sh",
        "--upgrade",
        "--tier",
        "2",
        "--adapter",
        "openai",
        "--model",
        "gpt-x",
        **OWNER,
    )
    shutil.copy(CONFIG / "tier3.yaml", CONFIG / "defaults.yaml")  # a Tier 3 file put back by hand
    (stubs / "log.jsonl").unlink()
    done = run(stubs, "setup-compose.sh", "--upgrade")
    assert done.returncode == 2 and "is a Tier 3 file, but the tier is 2" in done.stderr
    assert not [c for c in calls(stubs, "docker") if c["args"][0] == "compose"]


def test_f_t3_inst_02_compose_moves_from_tier_2_to_tier_3_and_back(owned: Harness, stubs: Path) -> None:
    mr = owned.mr()
    group = mr.project.rsplit("/", 1)[0]
    hooks_url = f"/api/v4/projects/{mr.project_id}/hooks"

    def ours() -> list[dict[str, Any]]:
        found = httpx.get(f"{GITLAB}{hooks_url}", headers={"PRIVATE-TOKEN": OPS_TOKEN}, timeout=30).json()
        return [h for h in found if h["url"] == "https://ai-review.test/v1/gitlab-events"]

    options = ("--gitlab-url", GITLAB, "--service-url", "https://ai-review.test", "--webhook-group", group)
    tier2 = run(stubs, "setup-compose.sh", *INSTALL[:3], *INSTALL[5:9], *options,
                GITLAB_MAINTAINER_TOKEN=OPS_TOKEN, GITLAB_READ_TOKEN="glpat-read", **SECRETS)  # fmt: skip
    assert tier2.returncode == 0 and len(ours()) == 1, tier2.stderr
    edited = (CONFIG / "defaults.yaml").read_text().replace("gpt-x", "gpt-edited")
    (CONFIG / "defaults.yaml").write_text(edited)

    to3 = run(stubs, "setup-compose.sh", "--upgrade", "--tier", "3", *TIER3_APP,
              GITLAB_MAINTAINER_TOKEN=OPS_TOKEN, **OWNER)  # fmt: skip
    assert to3.returncode == 0, to3.stderr
    assert "moving from Tier 2 to Tier 3" in to3.stderr
    assert "local_reviews" in yaml.safe_load((CONFIG / "defaults.yaml").read_bytes())
    assert "gpt-edited" in (CONFIG / "defaults.yaml.bak").read_text()  # the Tier 2 settings, kept
    (app,) = apps()
    assert client_id() == app["application_id"]
    env3 = lines(CONFIG / "service.env")
    assert len(env3["AI_REVIEW_SIGNING_KEY"]) == 64 and env3["GITLAB_API_TOKEN"] == "glpat-bot"
    assert not set(TIER2_ONLY) & set(env3)  # what only Tier 2 used is gone
    assert ours() == [] and f"{mr.project}: webhook removed" in to3.stderr
    assert lines(CONFIG / "setup.env")["WEBHOOK_GROUP"] == "''"

    back = ("--upgrade", "--tier", "2", "--adapter", "openai", "--model", "gpt-y")
    to2 = run(stubs, "setup-compose.sh", *back, AI_REVIEW_MODEL_API_KEY="sk-again", **OWNER)
    assert to2.returncode == 0, to2.stderr
    assert yaml.safe_load((CONFIG / "defaults.yaml").read_bytes())["model"]["model"] == "gpt-y"  # a new file
    assert apps() == [] and "removed the GitLab OAuth application" in to2.stderr  # Tier 2 has none
    assert lines(CONFIG / "setup.env")["OAUTH_GROUP"] == "''"
    env2 = lines(CONFIG / "service.env")
    assert "AI_REVIEW_SIGNING_KEY" not in env2 and env2["AI_REVIEW_MODEL_API_KEY"] == "sk-again"
    assert len(env2["GITLAB_WEBHOOK_SECRET"]) == 64  # made again
    assert "AI_REVIEW_MEM_LIMIT" not in lines(CONFIG / ".env")  # compose.yaml's Tier 2 sizes
    assert "webhooks: no --webhook-group" in to2.stderr  # the group was forgotten: give it again


def test_f_t3_inst_k8s_moves_to_tier_3_in_its_secret_and_values(owned: Harness, stubs: Path) -> None:
    run(stubs, "setup-k8s.sh", *K8S, GITLAB_READ_TOKEN="glpat-read", **SECRETS)
    done = run(stubs, "setup-k8s.sh", "--upgrade", "--tier", "3", "--gitlab-url", GITLAB, *TIER3_APP, **OWNER)
    assert done.returncode == 0, done.stderr
    assert apps()[0]["name"] == "AI Review (ai-review.test)"  # the service's address: https://HOST
    secret = lines(stubs / "secret.env")
    assert secret["GITLAB_API_TOKEN"] == "glpat-bot" and len(secret["AI_REVIEW_SIGNING_KEY"]) == 64
    assert not set(TIER2_ONLY) & set(secret)
    helm = calls(stubs, "helm")[-1]
    values = yaml.safe_load(helm["files"][f"{CONFIG}/values.yaml"])
    assert values["resources"]["limits"]["memory"] == "1Gi" and values["workVolume"] == {"sizeLimit": "1Gi"}
    assert "local_reviews" in helm["files"][f"defaults={CONFIG}/defaults.yaml"]


def test_f_t3_inst_aws_moves_to_tier_3_in_secrets_manager(owned: Harness, stubs: Path) -> None:
    aws = ("--aws-region", "eu-central-1")
    run(stubs, "setup-aws.sh", *K8S, *aws, **SECRETS)
    done = run(stubs, "setup-aws.sh", "--upgrade", "--tier", "3", "--gitlab-url", GITLAB, *TIER3_APP, **OWNER)
    assert done.returncode == 0, done.stderr
    stored = json.loads((stubs / "aws.json").read_text())
    assert set(stored) == {"GITLAB_API_TOKEN", "AI_REVIEW_SIGNING_KEY"}
    defaults = yaml.safe_load((CONFIG / "defaults.yaml").read_bytes())
    assert defaults["secrets"]["provider"] == "aws"  # the Tier 3 file reads Secrets Manager too


TAGGED = "registry.test/platform/ai-review:1.0.0"
PINNED = "registry.test/platform/ai-review@sha256:"


def test_the_image_tag_runs_pinned_by_the_registry_s_digest_seen_anew_at_each_upgrade(stubs: Path) -> None:
    first = json.dumps({TAGGED: [PINNED + "c" * 64]})
    done = run(stubs, "setup-compose.sh", *INSTALL[:2], TAGGED, *INSTALL[3:], STUB_IMAGES=first, **SECRETS)
    assert done.returncode == 0, done.stderr
    assert lines(CONFIG / ".env")["AI_REVIEW_IMAGE"] == PINNED + "c" * 64
    assert lines(CONFIG / "setup.env")["IMAGE"] == f"'{PINNED}{'c' * 64}'"
    assert ["pull", "--quiet", TAGGED] in [
        c["args"] for c in calls(stubs, "docker")
    ]  # a tag pushed again is seen
    again = json.dumps({TAGGED: [PINNED + "d" * 64]})  # the same image tag, pushed again
    upgraded = run(stubs, "setup-compose.sh", "--upgrade", "--image", TAGGED, STUB_IMAGES=again)
    assert upgraded.returncode == 0, upgraded.stderr
    assert lines(CONFIG / ".env")["AI_REVIEW_IMAGE"] == PINNED + "d" * 64


def test_an_image_only_on_this_machine_runs_by_its_tag_on_compose_only(stubs: Path) -> None:
    local = json.dumps({"ai-review:1.0.0": []})
    done = run(stubs, "setup-compose.sh", *INSTALL[:2], "ai-review:1.0.0", *INSTALL[3:], STUB_IMAGES=local,
               **SECRETS)  # fmt: skip
    assert done.returncode == 0, done.stderr
    assert (
        lines(CONFIG / ".env")["AI_REVIEW_IMAGE"] == "ai-review:1.0.0"
        and "only on this machine" in done.stderr
    )
    assert not [c for c in calls(stubs, "docker") if c["args"][:1] == ["pull"]]  # never looked for elsewhere
    shutil.rmtree(CONFIG)
    k8s = run(stubs, "setup-k8s.sh", *K8S[:2], "ai-review:1.0.0", *K8S[3:], STUB_IMAGES=local, **SECRETS)
    assert k8s.returncode == 2 and "is in no registry: push it to your registry" in k8s.stderr


def test_an_image_that_cannot_be_found_stops_the_install(stubs: Path) -> None:
    missing = run(stubs, "setup-compose.sh", *INSTALL[:2], "ai-review:9.9.9", *INSTALL[3:], **SECRETS)
    assert missing.returncode == 2 and "ai-review:9.9.9 is not on this machine" in missing.stderr
    unpulled = run(stubs, "setup-compose.sh", *INSTALL[:2], TAGGED, *INSTALL[3:], **SECRETS)
    assert unpulled.returncode == 2 and f"cannot pull {TAGGED} from registry.test" in unpulled.stderr
    assert not (CONFIG / "setup.env").exists()


def test_f_t3_inst_an_http_address_stops_the_move_to_tier_3_before_anything_changes(
    owned: Harness, stubs: Path
) -> None:
    plain = ("--service-url", "http://172.20.0.1:8090")
    run(stubs, "setup-compose.sh", *INSTALL_EMU[:-2], *plain, **SECRETS)
    tier2 = (CONFIG / "defaults.yaml").read_bytes()
    done = run(stubs, "setup-compose.sh", "--upgrade", "--tier", "3", *TIER3_APP, **OWNER)
    assert done.returncode == 2, done.stderr
    assert "Tier 3 accepts only HTTPS, but the service's address is http://172.20.0.1:8090" in done.stderr
    assert "--env AI_REVIEW_ALLOW_PLAIN_HTTP=1" in done.stderr
    assert (CONFIG / "defaults.yaml").read_bytes() == tier2 and not (CONFIG / "defaults.yaml.bak").exists()
    assert apps() == []

    allowed = run(stubs, "setup-compose.sh", "--upgrade", "--tier", "3", *TIER3_APP,
                  "--env", "AI_REVIEW_ALLOW_PLAIN_HTTP=1", **OWNER)  # fmt: skip
    assert allowed.returncode == 0, allowed.stderr  # a test installation
    assert 'configured the GitLab OAuth application "AI Review (172.20.0.1:8090)"' in allowed.stderr
    assert not (CONFIG / "defaults.yaml.new").exists()
    shutil.rmtree(CONFIG)
    fresh = run(stubs, "setup-compose.sh", *TIER3[:-2], *plain, GITLAB_API_TOKEN="glpat-bot", **OWNER)
    assert fresh.returncode == 2 and "Tier 3 accepts only HTTPS" in fresh.stderr  # a Tier 3 install too


def test_the_last_line_says_whether_the_action_finished(stubs: Path) -> None:
    installed = run(stubs, "setup-compose.sh", *INSTALL, **SECRETS)
    assert installed.stderr.splitlines()[-1] == "done: Tier 2 installed; the service runs", installed.stderr
    refused = run(stubs, "setup-compose.sh", "--upgrade", "--tier", "4")
    assert refused.stderr.splitlines()[-2:] == [
        "error: --tier is 2 or 3", "stopped: --upgrade did not finish (the error is above)"
    ]  # fmt: skip
    broken = run(
        stubs, "setup-compose.sh", "--upgrade", STUB_FAIL="compose"
    )  # no error line of the script's own
    assert broken.returncode != 0
    assert broken.stderr.splitlines()[-1] == "stopped: --upgrade did not finish (the error is above)"
    removed = run(stubs, "setup-compose.sh", "--uninstall")
    assert removed.stderr.splitlines()[-1] == f"done: uninstalled; {CONFIG}/defaults.yaml is kept"


def test_an_env_given_at_upgrade_is_added_to_those_of_the_install(stubs: Path) -> None:
    """Defect 2026-12-25: setup.env lost the line break after the last --env (a shell command substitution
    strips it), so the next --env was glued to it: AI_REVIEW_OIDC_ISSUER=http://localhostAI_REVIEW_ALLOW_…"""
    run(stubs, "setup-compose.sh", *INSTALL, "--env", "AI_REVIEW_OIDC_ISSUER=http://localhost", **SECRETS)
    done = run(stubs, "setup-compose.sh", "--upgrade", "--env", "LOG_LEVEL=DEBUG")
    assert done.returncode == 0, done.stderr
    env = lines(CONFIG / "service.env")
    assert (env["AI_REVIEW_OIDC_ISSUER"], env["LOG_LEVEL"]) == ("http://localhost", "DEBUG")
    again = run(stubs, "setup-compose.sh", "--upgrade", "--env", "LOG_LEVEL=INFO")  # the same name: replaced
    assert again.returncode == 0, again.stderr
    env = lines(CONFIG / "service.env")
    assert (env["AI_REVIEW_OIDC_ISSUER"], env["LOG_LEVEL"]) == ("http://localhost", "INFO")
