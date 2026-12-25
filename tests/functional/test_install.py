"""The installation bundles (plan step 19; design §8.4, §8.6): the Helm chart renders the hardened single
replica the design describes, with Helm 3 and Helm 4; the Compose bundle starts the service under its own
baseline and reviews like the suite's service does.

Helm and Compose run as containers of the environment's Docker, so nothing is installed on the machine.
"""

import shutil
import subprocess
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from tests.functional.harness import BOT_TOKEN, GITLAB, HOOK_SECRET, REPOS, SERVICE, SERVICE_NAME, Harness
from tests.unit.config.helpers import local_defaults_data
from tests.unit.engine.test_engine_with_emu import SCENARIO

DEPLOY = Path(__file__).resolve().parents[2] / "deploy"
HELM_IMAGES = ("alpine/helm:3.22.1", "alpine/helm:4.3.2")
REQUIRED = {
    "gitlabUrl": "https://gitlab.example.com",
    "existingSecret": "ai-review-env",
    "defaults": "version: 1\n",  # any text: the chart only passes it on
    "ingress": {"host": "ai-review.example.com", "tlsSecret": "ai-review-tls"},
    "networkPolicy": {"egress": {"gitlab": {"cidrs": ["10.0.0.0/24"]}}},
}


# ── the Helm chart ───────────────────────────────────────────────────────────


def _helm(
    env: Harness, image: str, *args: str, values: dict[str, Any] | None = None
) -> subprocess.CompletedProcess[str]:
    """``helm <args>`` on a copy of the chart in the shared volume, with ``values`` as a values file."""
    run = REPOS / "charts" / uuid.uuid4().hex[:8]
    shutil.copytree(DEPLOY / "helm", run)
    (run / "values.yaml").write_bytes(yaml.safe_dump(values or {}).encode())
    inside = f"/repos/charts/{run.name}"
    return subprocess.run(
        ["docker", "run", "--rm", "-v", f"{env.volume}:/repos:ro", image, *args, f"{inside}/ai-review",
         "-f", f"{inside}/values.yaml"],
        capture_output=True, text=True, timeout=180,
    )  # fmt: skip


def _render(env: Harness, values: dict[str, Any], image: str = HELM_IMAGES[0]) -> dict[str, dict[str, Any]]:
    done = _helm(env, image, "template", "ai-review", values=values)
    assert done.returncode == 0, done.stderr
    return {d["kind"]: d for d in yaml.safe_load_all(done.stdout) if d}


@pytest.mark.parametrize("image", HELM_IMAGES)
def test_f_inst_01_the_chart_lints_cleanly(env: Harness, image: str) -> None:
    done = _helm(env, image, "lint", "--strict", values=REQUIRED)
    assert done.returncode == 0 and "0 chart(s) failed" in done.stdout, done.stdout + done.stderr


def test_f_inst_02_the_chart_renders_one_hardened_replica(env: Harness) -> None:
    objects = _render(env, REQUIRED)
    assert set(objects) == {
        "Deployment",
        "PersistentVolumeClaim",
        "Service",
        "Ingress",
        "NetworkPolicy",
        "ServiceAccount",
        "ConfigMap",
    }  # fmt: skip  (defaults: required since 2026-12-08)
    deployment = objects["Deployment"]["spec"]
    assert deployment["replicas"] == 1 and deployment["strategy"] == {"type": "Recreate"}
    pod = deployment["template"]["spec"]
    assert pod["automountServiceAccountToken"] is False
    assert not (pod["hostNetwork"] or pod["hostPID"] or pod["hostIPC"])
    assert pod["securityContext"] == {
        "runAsNonRoot": True, "runAsUser": 10001, "runAsGroup": 10001, "fsGroup": 10001,
        "fsGroupChangePolicy": "OnRootMismatch", "seccompProfile": {"type": "RuntimeDefault"},
    }  # fmt: skip
    (container,) = pod["containers"]
    assert container["args"] == ["ai-review", "serve"]
    assert container["securityContext"] == {
        "allowPrivilegeEscalation": False, "privileged": False, "readOnlyRootFilesystem": True,
        "runAsNonRoot": True, "capabilities": {"drop": ["ALL"]}, "seccompProfile": {"type": "RuntimeDefault"},
    }  # fmt: skip
    # design §8.2: 5 reviews and 2 questions
    assert container["resources"] == {
        "requests": {"cpu": "1500m", "memory": "5Gi", "ephemeral-storage": "6Gi"},
        "limits": {"cpu": "4", "memory": "6656Mi", "ephemeral-storage": "8Gi"},
    }
    volumes = {v["name"]: v for v in pod["volumes"]}
    assert volumes["work"]["emptyDir"] == {"sizeLimit": "6Gi"}
    assert volumes["tmp"]["emptyDir"] == {"medium": "Memory", "sizeLimit": "64Mi"}
    # /config: the installation's defaults.yaml, required since 2026-12-08 (no default model); read-only
    assert {m["mountPath"] for m in container["volumeMounts"]} == {"/data", "/work", "/tmp", "/config"}
    assert next(m for m in container["volumeMounts"] if m["mountPath"] == "/config")["readOnly"] is True
    assert {p["httpGet"]["path"] for p in (container["livenessProbe"], container["readinessProbe"])} == {
        "/healthz", "/readyz"}  # fmt: skip
    assert container["envFrom"] == [{"secretRef": {"name": "ai-review-env"}}]
    assert {"name": "GITLAB_URL", "value": "https://gitlab.example.com"} in container["env"]
    claim = objects["PersistentVolumeClaim"]
    assert claim["spec"]["accessModes"] == ["ReadWriteOnce"]
    assert claim["spec"]["resources"]["requests"]["storage"] == "2Gi"
    assert claim["metadata"]["annotations"]["helm.sh/resource-policy"] == "keep"
    assert objects["ServiceAccount"]["automountServiceAccountToken"] is False
    assert objects["Ingress"]["spec"]["tls"] == [
        {"hosts": ["ai-review.example.com"], "secretName": "ai-review-tls"}
    ]


def test_f_inst_03_the_network_policy_denies_everything_else(env: Harness) -> None:
    values = {**REQUIRED, "networkPolicy": {"egress": {
        "gitlab": {"cidrs": ["10.0.0.0/24"]}, "models": {"cidrs": ["10.1.0.0/16"], "ports": [8000]},
    }}}  # fmt: skip
    policy = _render(env, values)["NetworkPolicy"]["spec"]
    assert policy["policyTypes"] == ["Ingress", "Egress"]
    (ingress,) = policy["ingress"]
    assert ingress["ports"] == [{"protocol": "TCP", "port": 8080}]
    dns, gitlab, models = policy["egress"]
    assert {p["port"] for p in dns["ports"]} == {53} and "to" not in dns
    assert gitlab == {
        "to": [{"ipBlock": {"cidr": "10.0.0.0/24"}}],
        "ports": [{"protocol": "TCP", "port": 443}],
    }
    assert models["ports"] == [{"protocol": "TCP", "port": 8000}]


def test_f_inst_04_the_digest_defaults_and_secret_files_options(env: Harness) -> None:
    values = {
        **REQUIRED, "existingSecret": "",
        "image": {"repository": "reg/ai-review", "digest": "sha256:" + "a" * 64},
        "secretFiles": {"enabled": True, "secretName": "ai-review-files"},
        "defaults": "version: 1\nsecrets:\n  provider: kubernetes\n",
    }  # fmt: skip
    objects = _render(env, values)
    pod = objects["Deployment"]["spec"]["template"]["spec"]
    (container,) = pod["containers"]
    assert container["image"] == "reg/ai-review@sha256:" + "a" * 64 and "envFrom" not in container
    volumes = {v["name"]: v for v in pod["volumes"]}
    assert volumes["secrets"]["secret"] == {"secretName": "ai-review-files", "defaultMode": 0o400}
    assert volumes["defaults"]["configMap"] == {"name": "ai-review-defaults"}
    assert {"name": "AI_REVIEW_DEFAULTS_FILE", "value": "/config/defaults.yaml"} in container["env"]
    assert objects["ConfigMap"]["data"]["defaults.yaml"].startswith("version: 1\nsecrets:")


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"gitlabUrl": ""}, "gitlabUrl is required"),
        ({"defaults": ""}, "defaults is required: the service's settings file"),
        ({"ingress": {"host": ""}}, "ingress.host is required"),
        ({"networkPolicy": {"egress": {"gitlab": {"cidrs": []}}}}, "give the CIDRs of GitLab"),
    ],
)
def test_f_inst_05_missing_required_values_are_named(
    env: Harness, change: dict[str, Any], message: str
) -> None:
    done = _helm(env, HELM_IMAGES[0], "template", "ai-review", values={**REQUIRED, **change})
    assert done.returncode != 0 and message in done.stderr, done.stderr


VAULT_SEED = """version: 1
secrets:
  provider: vault
  vault: {address: "https://vault.example.com:8200", auth_method: kubernetes, auth_mount: kubernetes,
          role: ai-review, token_file: /var/run/secrets/vault/token, mount: secret, path: ai-review}
"""
ELSEWHERE = "version: 1\nsecrets:\n  provider: kubernetes\n  kubernetes: {directory: /elsewhere}\n"
AWS_SEED = "version: 1\nsecrets:\n  provider: aws\n  aws: {region: eu-central-1, secret_id: ai-review/prod}\n"


def test_f_inst_07_a_secret_store_needs_no_kubernetes_secret(env: Harness) -> None:
    """defect (2026-12-11): the chart required a Kubernetes Secret even when the settings file names a secret
    store, so the service could not read AWS Secrets Manager or Vault itself on Kubernetes."""
    irsa = {"annotations": {"eks.amazonaws.com/role-arn": "arn:aws:iam::1:role/r"}}
    egress = {"gitlab": {"cidrs": ["10.0.0.0/24"]}, "secretStore": {"cidrs": ["10.9.0.0/24"]}}
    aws = _render(env, {**REQUIRED, "existingSecret": "", "defaults": AWS_SEED, "serviceAccount": irsa,
                        "networkPolicy": {"egress": egress}})  # fmt: skip
    pod = aws["Deployment"]["spec"]["template"]["spec"]
    (container,) = pod["containers"]
    assert "envFrom" not in container and pod["automountServiceAccountToken"] is False
    assert {"to": [{"ipBlock": {"cidr": "10.9.0.0/24"}}], "ports": [{"protocol": "TCP", "port": 443}]} in (
        aws["NetworkPolicy"]["spec"]["egress"]
    )
    # Vault: the service logs in with a short-lived token of its service account, for Vault's audience only
    vault = _render(env, {**REQUIRED, "existingSecret": "", "defaults": VAULT_SEED})
    pod = vault["Deployment"]["spec"]["template"]["spec"]
    (container,) = pod["containers"]
    volumes = {v["name"]: v for v in pod["volumes"]}
    assert volumes["vault-token"]["projected"]["sources"] == [
        {"serviceAccountToken": {"audience": "vault", "expirationSeconds": 3600, "path": "token"}}
    ]
    mount = next(m for m in container["volumeMounts"] if m["name"] == "vault-token")
    assert mount == {"name": "vault-token", "mountPath": "/var/run/secrets/vault", "readOnly": True}
    assert pod["automountServiceAccountToken"] is False  # still no token for the Kubernetes API


@pytest.mark.parametrize(
    ("change", "message"),
    [
        # environment (the default): the Secret with the variables
        ({"existingSecret": ""}, "secrets.provider environment: set existingSecret"),
        # kubernetes: mounted files, where the settings file looks for them
        ({"existingSecret": "", "defaults": "version: 1\nsecrets:\n  provider: kubernetes\n"},
         "secrets.provider kubernetes: set secretFiles.enabled and secretFiles.secretName"),
        ({"existingSecret": "", "secretFiles": {"enabled": True, "secretName": "s"},
          "defaults": ELSEWHERE},
         "secretFiles.mountPath (/var/run/secrets/ai-review) must be secrets.kubernetes.directory"),
        ({"defaults": "version: 1\nsecrets:\n  provider: vault\n  vault: {role: r}\n"},
         "secrets.vault.token_file is required"),
    ],
)  # fmt: skip
def test_f_inst_08_the_secrets_follow_the_settings_file(
    env: Harness, change: dict[str, Any], message: str
) -> None:
    done = _helm(env, HELM_IMAGES[0], "template", "ai-review", values={**REQUIRED, **change})
    assert done.returncode != 0 and message in done.stderr, done.stderr


def test_f_inst_09_the_image_ships_the_setup_scripts_bundle_and_chart(env: Harness) -> None:
    """defect (2026-12-11): the image had neither the Compose bundle nor the Helm chart, so whoever received
    only the image could not install Tier 2. ``ai-review deploy-files`` writes them out with the setup
    scripts, which can be run."""
    done = subprocess.run(
        ["docker", "run", "--rm", "--read-only", "--tmpfs", "/tmp", env.image, "sh", "-c",
         "ai-review deploy-files --output /tmp/d >&2 && cd /tmp/d && find . -type f | sort"
         " && stat -c %a setup/setup-compose.sh >&2 && sh setup/setup-compose.sh --help >&2"],
        capture_output=True, text=True, timeout=120,
    )  # fmt: skip
    assert done.returncode == 0, done.stderr
    shipped = {f.removeprefix("./") for f in done.stdout.split()}
    expected = {
        f"{part}/{f.relative_to(DEPLOY / part).as_posix()}"
        for part in ("setup", "compose", "helm/ai-review")
        for f in (DEPLOY / part).rglob("*")
        if f.is_file()
    }
    assert shipped == expected
    assert "755" in done.stderr.split()  # runnable
    assert "./setup-compose.sh --install" in done.stderr  # its help


# ── the Compose bundle ───────────────────────────────────────────────────────


def test_f_inst_06_the_compose_bundle_starts_hardened_and_reviews(env: Harness) -> None:
    """The bundle as shipped, plus a test override: the suite's network and repositories, no host port."""
    bundle = REPOS / "compose" / uuid.uuid4().hex[:8]
    shutil.copytree(DEPLOY / "compose", bundle)
    defaults, model_env = env.defaults()
    variables = {
        "GITLAB_URL": GITLAB, "GITLAB_API_TOKEN": BOT_TOKEN, "GITLAB_WEBHOOK_SECRET": HOOK_SECRET,
        "AI_REVIEW_DEFAULTS_FILE": defaults, **model_env,
    }  # fmt: skip
    (bundle / "service.env").write_bytes("".join(f"{k}={v}\n" for k, v in variables.items()).encode())
    override = {
        "services": {"ai-review": {
            "container_name": SERVICE_NAME, "ports": [], "networks": ["functional"],
            # defaults.yaml is read from the suite's volume, not ./defaults.yaml (a path on the Docker host)
            "volumes": ["ai-review-data:/data", "ai-review-work:/work", "repos:/repos:ro"],
            "environment": {"AI_REVIEW_DEFAULTS_FILE": defaults},
        }},
        "networks": {"functional": {"external": True, "name": env.network}},
        "volumes": {"repos": {"external": True, "name": env.volume}},
    }  # fmt: skip
    text = yaml.safe_dump(override).replace("ports: []", "ports: !reset []")
    text = text.replace("    volumes:\n", "    volumes: !override\n")  # the service's list, not merged
    (bundle / "override.yaml").write_bytes(text.encode())
    project = f"aireview{bundle.name}"
    compose = ["docker-compose", "-p", project, "-f", "compose.yaml", "-f", "override.yaml"]
    environ = {"AI_REVIEW_IMAGE": env.image, "PATH": "/usr/local/bin:/usr/bin:/bin"}
    env.stop_service()
    up = subprocess.run(
        [*compose, "up", "-d"], cwd=bundle, env=environ, capture_output=True, text=True, timeout=300
    )
    try:
        assert up.returncode == 0, up.stdout + up.stderr
        env._wait_service()
        logs = env.service_logs()
        assert "sandbox:" not in logs  # the bundle's own baseline satisfies the service's start-up check
        env.scenario(SCENARIO)
        mr = env.mr()
        job = env.submit(mr)
        assert job.code == 1, job.out + job.err + env.service_logs()[-3000:]  # F-GATE-01 through the bundle
        assert len(env.threads(mr)) == 2
        env.hook(mr)
        env.command(mr, "/ai-review")
        reviews = env.wait_reviews_done(mr, count=2)
        assert all(r["status"] == "succeeded" for r in reviews), reviews
    finally:
        subprocess.run([*compose, "down", "-v"], cwd=bundle, env=environ, capture_output=True, text=True,
                       timeout=300)  # fmt: skip


# ── Tier 3 (tier-3 plan T13): the same chart and bundle, a Tier 3 defaults.yaml ──────────────


def _tier3_defaults_text() -> str:
    return yaml.safe_dump(local_defaults_data(), sort_keys=False)


TIER3_REQUIRED = {**REQUIRED, "defaults": "", "existingSecret": "ai-review-env"}


@pytest.mark.parametrize("image", HELM_IMAGES)
def test_f_t3_inst_04_the_chart_renders_tier_3_without_a_model_or_webhook(env: Harness, image: str) -> None:
    values = {**TIER3_REQUIRED, "defaults": _tier3_defaults_text()}
    linted = _helm(env, image, "lint", "--strict", values=values)
    assert linted.returncode == 0 and "0 chart(s) failed" in linted.stdout, linted.stdout + linted.stderr
    objects = _render(env, values, image)
    (container,) = objects["Deployment"]["spec"]["template"]["spec"]["containers"]
    variables = {e["name"]: e.get("value") for e in container["env"]}
    # the ingress ends TLS: the service believes its X-Forwarded-Proto, and the policy lets only it in
    assert variables["FORWARDED_ALLOW_IPS"] == "*"
    assert objects["NetworkPolicy"]["spec"]["ingress"][0]["ports"] == [{"protocol": "TCP", "port": 8080}]
    egress = objects["NetworkPolicy"]["spec"]["egress"]
    assert [rule.get("to") for rule in egress if rule.get("to")] == [[{"ipBlock": {"cidr": "10.0.0.0/24"}}]]
    assert "local_reviews" in objects["ConfigMap"]["data"]["defaults.yaml"]
    assert not any("MODEL" in name or "WEBHOOK" in name for name in variables)


def test_f_t3_inst_01_the_compose_bundle_serves_tier_3_behind_its_tls_proxy(env: Harness) -> None:
    """The bundle as shipped, without the tests' plain HTTP: only what the reverse proxy says came over TLS
    is served (FORWARDED_ALLOW_IPS in compose.yaml)."""
    bundle = REPOS / "compose" / uuid.uuid4().hex[:8]
    shutil.copytree(DEPLOY / "compose", bundle)
    defaults, local_env = env.local_defaults()
    variables = {
        "GITLAB_URL": GITLAB, "GITLAB_API_TOKEN": BOT_TOKEN, "AI_REVIEW_DEFAULTS_FILE": defaults,
        "AI_REVIEW_SIGNING_KEY": local_env["AI_REVIEW_SIGNING_KEY"],
    }  # fmt: skip
    (bundle / "service.env").write_bytes("".join(f"{k}={v}\n" for k, v in variables.items()).encode())
    override = {
        "services": {"ai-review": {
            "container_name": SERVICE_NAME, "ports": [], "networks": ["functional"],
            "volumes": ["ai-review-data:/data", "ai-review-work:/work", "repos:/repos:ro"],
            "environment": {"AI_REVIEW_DEFAULTS_FILE": defaults},
        }},
        "networks": {"functional": {"external": True, "name": env.network}},
        "volumes": {"repos": {"external": True, "name": env.volume}},
    }  # fmt: skip
    text = yaml.safe_dump(override).replace("ports: []", "ports: !reset []")
    text = text.replace("    volumes:\n", "    volumes: !override\n")
    (bundle / "override.yaml").write_bytes(text.encode())
    project = f"aireview{bundle.name}"
    compose = ["docker-compose", "-p", project, "-f", "compose.yaml", "-f", "override.yaml"]
    environ = {"AI_REVIEW_IMAGE": env.image, "PATH": "/usr/local/bin:/usr/bin:/bin"}
    env.stop_service()
    up = subprocess.run(
        [*compose, "up", "-d"], cwd=bundle, env=environ, capture_output=True, text=True, timeout=300
    )
    try:
        assert up.returncode == 0, up.stdout + up.stderr
        env._wait_service()  # started without a model
        ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
        plain = httpx.post(f"{SERVICE}/mcp", json=ping, timeout=30)
        assert plain.status_code == 403 and "https-required" in plain.text  # HTTPS only
        proxied = {"X-Forwarded-Proto": "https", "Host": "ai-review.example.com"}  # as the TLS proxy sends
        challenged = httpx.post(f"{SERVICE}/mcp", json=ping, headers=proxied, timeout=30)
        assert challenged.status_code == 401, challenged.text
        metadata_url = "https://ai-review.example.com/.well-known/oauth-protected-resource/mcp"
        assert f'resource_metadata="{metadata_url}"' in challenged.headers["www-authenticate"]
        path = metadata_url.removeprefix("https://ai-review.example.com")
        metadata = httpx.get(f"{SERVICE}{path}", headers=proxied, timeout=30).json()
        assert metadata["resource"] == "https://ai-review.example.com/mcp"
        assert metadata["authorization_servers"] == [GITLAB]
    finally:
        subprocess.run([*compose, "down", "-v"], cwd=bundle, env=environ, capture_output=True, text=True,
                       timeout=300)  # fmt: skip


def test_f_t3_inst_03_a_tier_3_service_without_its_signing_key_does_not_start(env: Harness) -> None:
    defaults, _ = env.local_defaults()
    done = subprocess.run(
        # the container baseline the service checks first (`sandbox: …`), as the bundles give it
        ["docker", "run", "--rm", "--read-only", "--cap-drop", "ALL",
         "--security-opt", "no-new-privileges:true", "--user", "10001:10001", "--tmpfs", "/tmp",
         "--network", env.network, "-v", f"{env.volume}:/repos:ro",
         "-e", f"AI_REVIEW_DEFAULTS_FILE={defaults}", "-e", f"GITLAB_URL={GITLAB}",
         "-e", f"GITLAB_API_TOKEN={BOT_TOKEN}", env.image, "ai-review", "serve"],
        capture_output=True, text=True, timeout=120,
    )  # fmt: skip
    assert done.returncode != 0 and "AI_REVIEW_SIGNING_KEY" in done.stdout + done.stderr, done.stderr
