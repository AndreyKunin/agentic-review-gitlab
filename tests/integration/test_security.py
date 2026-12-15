"""Security of the installation on a real cluster (test plan §5.7, I-SEC): the pod's hardening, Pod Security
admission, the NetworkPolicy as k3s enforces it, and no secret anywhere it could leak to."""

import json
from typing import Any

from tests.integration.harness import It, Mr
from tests.integration.provision import LLM_HOST

SELECTOR = {"app.kubernetes.io/name": "ai-review", "app.kubernetes.io/instance": "ai-review"}
RESTRICTED = {  # what the namespace's restricted profile asks of any pod
    "allowPrivilegeEscalation": False,
    "capabilities": {"drop": ["ALL"]},
    "runAsNonRoot": True,
    "seccompProfile": {"type": "RuntimeDefault"},
}


def test_i_sec_01_the_running_pod_is_hardened(it: It) -> None:
    (pod,) = it.service_pods()
    spec = pod["spec"]
    assert spec["automountServiceAccountToken"] is False
    assert spec["securityContext"].get("runAsNonRoot") is True
    for container in spec["containers"]:
        context = container["securityContext"]
        assert context["allowPrivilegeEscalation"] is False and context["readOnlyRootFilesystem"] is True
        assert context["capabilities"]["drop"] == ["ALL"] and not context.get("privileged")
        assert container["resources"]["limits"] and container["resources"]["requests"], container["resources"]
    mounts = {m["mountPath"] for c in spec["containers"] for m in c.get("volumeMounts", [])}
    assert "/var/run/secrets/kubernetes.io/serviceaccount" not in mounts


def test_i_sec_02_a_privileged_pod_is_refused_in_the_services_namespace(it: It) -> None:
    pod = {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {"name": "it-privileged", "namespace": "ai-review"},
        "spec": {"containers": [{"name": "c", "image": it.settings.image, "imagePullPolicy": "Never",
                                 "securityContext": {"privileged": True}}]},
    }  # fmt: skip
    refused = it.kubectl_run("apply", "--dry-run=server", "-f", "-", stdin=json.dumps(pod))
    assert refused.returncode != 0 and "violates PodSecurity" in refused.stderr, refused.stderr


def test_i_sec_03_the_policy_lets_the_service_reach_only_what_it_needs(it: It) -> None:
    probe = (
        "import socket, time\n"
        "def reach(host, port):\n"
        "    try:\n"
        "        socket.create_connection((host, port), 3).close()\n"
        "        return 'open'\n"
        "    except OSError:\n"
        "        return 'closed'\n"
        # k3s's policy controller programs a new pod's rules only after it sees the pod: how long that takes
        "started = time.monotonic()\n"
        f"while reach({it.settings.host!r}, {int(it.settings.service_port)}) == 'open' and "
        "time.monotonic() - started < 60:\n"
        "    time.sleep(1)\n"
        "print('unrestricted-for', round(time.monotonic() - started))\n"
        f"print('gitlab', reach({it.settings.host!r}, 80))\n"
        f"print('model', reach({LLM_HOST!r}, 8080))\n"
        "print('elsewhere', reach('1.1.1.1', 443))\n"
        # the host's port 8088 (the cluster's load balancer) answers every pod but this one
        f"print('host-8088', reach({it.settings.host!r}, {int(it.settings.service_port)}))\n"
    )
    overrides: dict[str, Any] = {
        "spec": {
            "automountServiceAccountToken": False,
            "containers": [{"name": "probe", "image": it.settings.image, "imagePullPolicy": "Never",
                            "command": ["python", "-c", probe], "securityContext": RESTRICTED}],
        }
    }  # fmt: skip
    labels = ",".join(f"{k}={v}" for k, v in SELECTOR.items())
    done = it.kubectl_run(
        "-n", "ai-review", "run", "it-policy-probe", "--rm", "-i", "--restart=Never",
        f"--image={it.settings.image}", f"--labels={labels}", f"--overrides={json.dumps(overrides)}",
        "--pod-running-timeout=2m",
    )  # fmt: skip
    seen = dict(line.split() for line in done.stdout.splitlines() if line.count(" ") == 1)
    window = int(seen.pop("unrestricted-for", "-1"))
    print(f"I-SEC-03: a new pod with the service's labels was unrestricted for {window} s")
    assert 0 <= window < 60, done.stdout
    assert seen == {"gitlab": "open", "model": "open", "elsewhere": "closed", "host-8088": "closed"}, (
        done.stdout,
        done.stderr[-1000:],
    )


def test_i_sec_04_no_secret_in_logs_notes_model_requests_or_the_database(it: It) -> None:
    markers = {
        "the bot's token": it.users["bot"]["token"],
        "the operator's token": it.users["ops"]["token"],
        "the developer's token": it.users["dev"]["token"],
        "the webhook secret": it.webhook_secret,
    }
    logs = it.kubectl("-n", "ai-review", "logs", "deploy/ai-review", "--all-containers")
    requests = json.dumps(it.llm_requests())
    data = it.service_data()
    assert data, "the service's database was not read"
    notes = []
    for tier in ("tier1", "tier2"):
        project = it.projects[tier]["sample-monorepo"]
        mrs = it._ok(it.dev.get(f"/projects/{project}/merge_requests", params={"per_page": 30}))
        for found in mrs:
            mr = Mr(project, found["iid"], found["source_branch"], tier)
            notes += [n["body"] for d in it.discussions(mr) for n in d["notes"]]
    assert notes, "no notes to search"
    leaks = [
        f"{name} in {where}"
        for name, value in markers.items()
        for where, text in (
            ("the pod's log", logs),
            ("llm-emu's requests", requests),
            ("MR notes", "\n".join(notes)),
        )
        if value in text
    ] + [f"{name} in the database" for name, value in markers.items() if value.encode() in data]
    assert leaks == []  # names only: a failure never prints a secret
