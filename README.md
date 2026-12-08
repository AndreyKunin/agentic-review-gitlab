# AI Code Review for GitLab

AI Code Review gives every merge request an automatic first review from an AI model, posted in the MR as
review threads and a summary note, the way a human reviewer comments. It reviews what the MR changes — not the
code that was already there — and runs in the MR's pipeline, where a critical finding fails the pipeline until
someone fixes it or accepts it by resolving its thread. Teams tune it with a small file in their repository:
whether it runs, how strict it is, and their own rules in plain language. It works with Anthropic, OpenAI,
Google Gemini, AWS Bedrock, Azure OpenAI, Google Vertex AI or a self-hosted OpenAI-compatible server (vLLM),
always through a company account (see [Licensing](#licensing)). It comes in two sizes: a CI job only (Tier 1),
or a CI job plus a small service that adds comment commands, questions, resume after failures and a daily
budget (Tier 2).

Parts of this README marked by `<!-- generated:… -->` comments are generated from the code: run
`make readme` (or `ai-review docs readme`) after changing settings, variables, commands, messages or the API,
and `ai-review docs readme --check` to see whether the README is up to date. `openapi.json` is written with it.

**Contents:** [Quick start](#quick-start) · [Choose a tier](#choose-a-tier) · [Installation](#installation) ·
[Configuration](#configuration) · [Using it in a merge request](#using-it-in-a-merge-request) ·
[When something goes wrong](#when-something-goes-wrong) · [Command reference](#command-reference) ·
[API reference](#api-reference) · [Licensing](#licensing) · what changed in each version:
[CHANGELOG.md](CHANGELOG.md)

## Quick start

Tier 1 — the review runs in the MR's pipeline; nothing is deployed outside GitLab.

1. **Publish the image.** Build the `runtime` target of the `Dockerfile` and push it to a registry your runners
   can pull from, e.g. `registry.example.com/platform/ai-review:1`.
2. **Add CI/CD variables** at group level, masked: `GITLAB_API_TOKEN` (a bot user's token, role Developer,
   scope `api`) and the model key your `defaults.yaml` names — `ANTHROPIC_API_KEY` with the built-in defaults.
3. **Register a runner** with the tag `ai-review` and `limit = 5`, unprivileged (see
   [Tier 1 on GitLab runners](#tier-1-on-gitlab-runners)).
4. **Include GitLab Secret Detection — required.** The reviewer reads its report and never sends code with a
   detected secret to the model; without the report it does not review.
5. **Include the component** (publish this repository as the CI/CD component project, e.g. `platform/ai-review`,
   and tag a release `1.x.y`):

   ```yaml
   # .gitlab-ci.yml
   include:
     - template: Jobs/Secret-Detection.gitlab-ci.yml
     - component: $CI_SERVER_FQDN/platform/ai-review/ai-review@1
   variables:
     AST_ENABLE_MR_PIPELINES: "true"   # Secret Detection also runs in MR pipelines
   ```

6. **Opt the project in:** add `ai-review-rules.yaml` to the repository root on the target branch:

   ```yaml
   version: 1
   enabled: true
   ```

Open an MR: the `ai-review` job posts a summary note and threads, and fails the pipeline when a critical
finding is open. The component's inputs:

<!-- generated:component-inputs start -->
| Input | Default | Description |
|---|---|---|
| `stage` | `test` | Pipeline stage of the jobs. |
| `image` | `registry.example.com/platform/ai-review:1` | The ai-review image. |
| `timeout` | `35m` | Job time limit (review limit + margin); the job stops itself 2 minutes earlier. |
| `secret_detection_report` | `gl-secret-detection-report.json` | Report of the GitLab Secret Detection job, which runs before this one. |
| `analyser_artifacts` | `[]` | Further analyser report files from earlier jobs. |
| `runner_tags` | `["ai-review"]` | Tier 1 runs on the dedicated runner whose limit caps concurrent reviews. |
<!-- generated:component-inputs end -->

## Choose a tier

| Consider | Tier 1 | Tier 2 |
|---|---|---|
| Something to operate | Nothing beyond GitLab runners | One container, one volume, one ingress |
| Where secrets live | GitLab CI/CD variables, masked, at group level. MR pipelines on unprotected branches only get unprotected variables, so keep the bot token's scope and the model key's spend limit small. | A Kubernetes Secret, a cloud secret store, Vault/OpenBao or a Compose env file, inside the service only. CI jobs authenticate with short-lived ID tokens and never see the model or GitLab keys. |
| Token budget control | Per review only | Per review and per day |
| User experience | Review and gate | Review, gate, commands, questions, resume |
| Good for | Trying it out; small teams; projects that only need the gate | Organisation-wide use |

| Function | Tier 1 | Tier 2 |
|---|---|---|
| Review in the MR pipeline, merge gate | ✅ | ✅ |
| Whole-MR review with child agents, verification, summary note, inline threads | ✅ | ✅ |
| All seven model access routes | ✅ | ✅ |
| Later pipelines re-review only while the MR is blocked | ✅ (state in the summary note) | ✅ |
| Threads updated, fixed findings resolved, no duplicate comments | ✅ | ✅ |
| Manual job "ai-review: review now" (never blocks) | ✅ | ✅ |
| A system error never fails the pipeline | ✅ | ✅ |
| Per-review token and time limit | ✅ | ✅ |
| Daily token budget | — (use the provider's spend limit) | ✅ |
| Resume a failed review from the step that failed | — (runs again from the start) | ✅ |
| `/ai-review` comment commands (review, full, retry, ask) | — | ✅ |
| Answers to questions in the MR | — | ✅ |
| Reconfigure without redeploying | — (edit the CI variable or the image) | ✅ |
| Model and GitLab credentials kept out of CI | — | ✅ |

Tier 1 is a strict subset of Tier 2: moving up means installing the service and setting one group CI/CD
variable, `AI_REVIEW_SERVICE_URL`. Project files do not change.

## Installation

### Prerequisites

- **A bot user** in GitLab with the Developer role in the reviewed projects and a token with scope `api`
  (`GITLAB_API_TOKEN`). It reads MRs, posts reviews, and replies to and resolves its own threads.
  Optionally a second, read-only token for cloning (`GITLAB_READ_TOKEN`).
- **Model access through a company account** — an API account, a cloud platform or your own vLLM server
  (see [Licensing](#licensing)); one adapter per installation.
- **Somewhere to run it:** GitLab runners (Tier 1); Kubernetes or a VM with Docker Compose (Tier 2).
- **Outbound network** to GitLab and the model endpoint only (see
  [Allowed outbound hosts](#allowed-outbound-hosts)).

### Tier 1 on GitLab runners

1. Publish the image and the component, set the CI/CD variables (see [Quick start](#quick-start)). To replace
   the built-in `defaults.yaml`, add a **File**-type variable `AI_REVIEW_DEFAULTS_FILE`.
2. Register a runner with the tag `ai-review`. Its `limit` caps how many reviews run at once, as
   `concurrency.max_reviews` does in Tier 2. The job needs no privilege at all:

   ```toml
   [[runners]]
     name = "ai-review"
     executor = "docker"              # or kubernetes
     limit = 5
     [runners.docker]
       privileged = false
       cap_drop = ["ALL"]
       security_opt = ["no-new-privileges"]
       allowed_images = ["registry.example.com/platform/ai-review:*"]
   ```

   The image runs as user 10001. The Docker executor has no read-only root, tmpfs or process-limit setting, so
   the job prints `sandbox: warning: …` lines for what is missing and goes on. With the Kubernetes executor,
   give the job pods a security context like the service's (non-root, no privilege escalation, all
   capabilities dropped). One job needs about 700 MiB of memory, 0.25–2 vCPU and 1 GiB of disk (see
   [Sizing](#sizing)).
3. In each project: include the component and add `ai-review-rules.yaml` (see
   [Project settings](#project-settings-ai-review-rulesyaml)).

The component (`templates/ai-review.yml`):

<!-- generated:file-component start -->
```yaml
# The ai-review CI/CD component — set-up steps: the README's Quick start. A project includes it with
#
#   include:
#     - component: $CI_SERVER_FQDN/platform/ai-review/ai-review@1
#
# and sets, as masked CI/CD variables: GITLAB_API_TOKEN (the bot's token) and the model credentials its
# installation's defaults.yaml names. Tier 2 is chosen by setting AI_REVIEW_SERVICE_URL; otherwise the jobs
# review in the job (Tier 1).
spec:
  inputs:
    stage:
      default: test
      description: Pipeline stage of the jobs.
    image:
      default: registry.example.com/platform/ai-review:1
      description: The ai-review image.
    timeout:
      default: 35m
      description: Job time limit (review limit + margin); the job stops itself 2 minutes earlier.
    secret_detection_report:
      default: gl-secret-detection-report.json
      description: Report of the GitLab Secret Detection job, which runs before this one.
    analyser_artifacts:
      type: array
      default: []
      description: Further analyser report files from earlier jobs.
    runner_tags:
      type: array
      default: [ai-review]
      description: Tier 1 runs on the dedicated runner whose limit caps concurrent reviews.
---
.ai-review:
  stage: $[[ inputs.stage ]]
  image:
    name: $[[ inputs.image ]]
    entrypoint: [""]
  timeout: $[[ inputs.timeout ]]
  tags: $[[ inputs.runner_tags ]]
  resource_group: ai-review-$CI_MERGE_REQUEST_IID
  rules:
    - if: $CI_PIPELINE_SOURCE == "merge_request_event"
  needs:
    - job: secret_detection
      artifacts: true
      optional: true
  id_tokens:
    AI_REVIEW_ID_TOKEN:
      aud: ai-review
  variables:
    GIT_STRATEGY: none # the reviewer clones what it needs itself
    GITLAB_URL: $CI_SERVER_URL
    AI_REVIEW_SECRET_REPORT: $[[ inputs.secret_detection_report ]]
    # the leading space keeps it a string: alone, an array input stays an array, which GitLab refuses as a
    # variable; inside a string GitLab writes it as JSON (checked on GitLab 19.6.2)
    AI_REVIEW_REPORTS: ' $[[ inputs.analyser_artifacts ]]'

ai-review:
  extends: .ai-review
  allow_failure:
    exit_codes: [2] # a system error never fails the pipeline
  script:
    - |
      if [ -n "$AI_REVIEW_SERVICE_URL" ]; then
        exec ai-review submit --wait
      fi
      exec ai-review run --secret-report "$AI_REVIEW_SECRET_REPORT" --reports-json "$AI_REVIEW_REPORTS"

"ai-review: review now":
  extends: .ai-review
  rules:
    - if: $CI_PIPELINE_SOURCE == "merge_request_event"
      when: manual
  allow_failure: true # never blocks
  script:
    - |
      if [ -n "$AI_REVIEW_SERVICE_URL" ]; then
        exec ai-review submit --wait --on-demand
      fi
      exec ai-review run --on-demand --secret-report "$AI_REVIEW_SECRET_REPORT" --reports-json "$AI_REVIEW_REPORTS"
```
<!-- generated:file-component end -->

### Tier 2 on Kubernetes (Helm)

The chart is in `deploy/helm/ai-review` (Helm 3 and 4). It runs **one** replica (`strategy: Recreate`, so an
upgrade never runs two copies on one SQLite file), keeps its database on a `ReadWriteOnce` volume (block
storage, not NFS) and has a default-deny NetworkPolicy.

1. A namespace that refuses anything privileged:

   ```sh
   kubectl create namespace ai-review
   kubectl label namespace ai-review pod-security.kubernetes.io/enforce=restricted
   ```

2. The service's secrets, e.g. as a Secret (or produced by External Secrets, Sealed Secrets or Vault; see
   [Secrets of the service](#secrets-of-the-service)):

   ```sh
   kubectl -n ai-review create secret generic ai-review-env \
     --from-literal=GITLAB_API_TOKEN=… --from-literal=GITLAB_WEBHOOK_SECRET=… \
     --from-literal=ANTHROPIC_API_KEY=…
   ```

3. A values file. Required: `gitlabUrl`, `existingSecret` (or `secretFiles`), `ingress.host` while the ingress
   is on, and at least one egress destination of the network policy. A NetworkPolicy knows addresses, not host
   names: give GitLab's CIDRs and, for public model APIs, an egress proxy's.
4. `helm install ai-review deploy/helm/ai-review -n ai-review -f values.yaml`, then the steps it prints:
   the comment webhooks (see [Comment webhooks](#comment-webhooks)) and the group CI/CD variable
   `AI_REVIEW_SERVICE_URL=https://<the service's host>`. Remove the model and GitLab keys from CI/CD variables
   if Tier 1 ran before.
5. [Verify the installation](#verify-the-installation).

**Settings through the API or through Helm — choose one.** Either change `defaults.yaml` with
`ai-review admin configuration set` (no redeploy; see
[Changing settings without redeploying](#changing-settings-without-redeploying-tier-2)), or keep it in
`values.yaml` (`seedDefaults`) and **redeploy for every change** — and then never call the configuration
endpoint: a change made through the API lasts only until the seed changes, which then replaces it without
merging.

The chart's `values.yaml`:

<!-- generated:file-helm-values start -->
```yaml
# The AI review service on Kubernetes. Required: gitlabUrl, existingSecret (or secretFiles),
# ingress.host, and — with the network policy on, as it is by default — where GitLab and the model are.

image:
  repository: registry.example.com/platform/ai-review
  tag: "1"
  digest: ""                  # sha256:… — set it: a digest pins exactly what was scanned
  pullPolicy: IfNotPresent
imagePullSecrets: []

gitlabUrl: ""                 # https://gitlab.example.com
admins: []                    # GitLab usernames allowed to use the admin API (AI_REVIEW_ADMINS)
logLevel: INFO

# The service's secrets (GITLAB_API_TOKEN, GITLAB_WEBHOOK_SECRET, the model key), one of:
existingSecret: ""            # a Secret whose keys become environment variables (secrets.provider: environment)
secretFiles:                  # or a Secret mounted as files (secrets.provider: kubernetes in the seed defaults)
  enabled: false
  secretName: ""
  mountPath: /var/run/secrets/ai-review
# Either may be produced by External Secrets, Sealed Secrets or Vault; the chart only references it.

# defaults.yaml for the FIRST start only; afterwards the active configuration lives on the volume
# and changes go through the API (`ai-review admin configuration set`). Empty: the built-in defaults.
seedDefaults: ""

extraEnv: []                  # further plain variables, e.g. [{name: AI_REVIEW_PROJECT_FILE, value: …}]

service:
  port: 8080

ingress:
  enabled: true
  className: ""
  host: ""                    # ai-review.example.com
  tlsSecret: ""               # a TLS Secret for the host; the ingress terminates TLS
  annotations: {}

persistence:                  # /data: SQLite, active configuration, backups — block storage, not NFS
  existingClaim: ""
  storageClass: ""
  size: 2Gi

workVolume:                   # /work: one workspace per running review, on the node's disk
  sizeLimit: 6Gi
tmpVolume:                    # /tmp, in memory
  sizeLimit: 64Mi

resources:                    # 5 reviews and 2 questions at once
  requests: { cpu: 1500m, memory: 5Gi, ephemeral-storage: 6Gi }
  limits: { cpu: "4", memory: 6656Mi, ephemeral-storage: 8Gi }

# a review finishes its current step on SIGTERM and resumes at the next start
terminationGracePeriodSeconds: 300

serviceAccount:
  name: ""                    # default: the release name
  annotations: {}             # IRSA / Workload Identity for keyless cloud models

runtimeClassName: ""          # e.g. gvisor, where the cluster offers a stronger sandbox
podAnnotations: {}
nodeSelector: {}
tolerations: []
affinity: {}

# Default deny. A NetworkPolicy knows addresses, not host names: give the CIDRs of GitLab and of
# the model endpoint, or of the egress proxy that reaches public model APIs. DNS is always allowed.
networkPolicy:
  enabled: true
  ingressFrom:                # who may call the service: the ingress controller's pods
    namespaceSelector: { matchLabels: { kubernetes.io/metadata.name: ingress-nginx } }
    podSelector: {}
  egress:
    gitlab: { cidrs: [], ports: [443] }
    models: { cidrs: [], ports: [443] }
    proxy: { cidrs: [], ports: [3128] }
    extra: []                 # further egress rules, as Kubernetes writes them
```
<!-- generated:file-helm-values end -->

### Tier 2 on AWS

| Option | When | How |
|---|---|---|
| **EKS** (recommended) | An EKS cluster exists | The Helm chart, plus the items below |
| **EC2 + Docker Compose** | No Kubernetes | The Compose bundle on one instance, plus the items below |
| ECS / Fargate | — | **Not supported:** Fargate's persistent storage is EFS, a network file system; the service keeps SQLite on block storage |

| Item | Setting |
|---|---|
| **Bedrock without keys** | An IAM role for the pod (IRSA or EKS Pod Identity) or the instance profile, allowing only `bedrock:InvokeModel` and `bedrock:InvokeModelWithResponseStream` on the model ARNs your `defaults.yaml` names |
| **Secrets** | AWS Secrets Manager, read by the service itself (`secrets.provider: aws`), or through External Secrets (EKS), or written by a start-up script into `.env.local` with mode `0400` (EC2) — never in user data or plain-text task definitions |
| **Storage** | EBS `gp3`, encrypted |
| **Instance metadata** | IMDSv2 only, hop limit 1, so pods cannot reach the node's role |
| **Network** | Private subnets; outbound through NAT, ideally an egress proxy or AWS Network Firewall with a host-name allow-list; inbound HTTPS only from the load balancer |
| **Ingress** | An ALB with an ACM certificate, limited to GitLab's and the administrators' addresses where possible |
| **Admin access to EC2** | SSM Session Manager; no SSH port |

More detail: `deploy/aws/README.md`.

### Tier 2 on Docker Compose

For one VM, on-premises or in a cloud, without Kubernetes. The bundle is `deploy/compose`.

1. Docker Engine with the Compose plugin; user-namespace remapping or rootless Docker if the host's policy
   asks for it.
2. Copy `deploy/compose`; create the secrets file and protect it:
   `cp .env.example .env.local && chmod 0400 .env.local`, then fill it in. Never commit it.
3. A TLS reverse proxy in front of `127.0.0.1:8080` — e.g. Caddy with `Caddyfile.example`.
4. Restrict outbound traffic to DNS, GitLab and the model endpoint (host firewall or egress proxy).
5. Start it with the scanned image pinned by digest:
   `AI_REVIEW_IMAGE=registry.example.com/platform/ai-review@sha256:… docker compose up -d`.
6. In GitLab: the comment webhooks and the group CI/CD variable `AI_REVIEW_SERVICE_URL`, as for Kubernetes;
   then [verify the installation](#verify-the-installation).

`compose.yaml`:

<!-- generated:file-compose start -->
```yaml
# The AI review service on one machine with Docker Compose. Put a TLS reverse proxy in front of
# 127.0.0.1:8080 (Caddyfile.example) and restrict outbound traffic to DNS, GitLab and the model endpoints with
# the host firewall or an egress proxy.
#
#   cp .env.example .env.local && chmod 0400 .env.local      # fill in the secrets; never in Git
#   AI_REVIEW_IMAGE=registry.example.com/platform/ai-review@sha256:… docker compose up -d

services:
  ai-review:
    image: ${AI_REVIEW_IMAGE:?set AI_REVIEW_IMAGE to the scanned image, pinned by digest}
    command: ["ai-review", "serve"]
    # the container baseline; the service refuses to start without it (`sandbox: …`)
    user: "10001:10001"
    read_only: true
    cap_drop: [ALL]
    security_opt: ["no-new-privileges:true"]
    pids_limit: 256
    env_file: .env.local
    environment:
      AI_REVIEW_DATA_DIR: /data
      AI_REVIEW_WORK_DIR: /work
    volumes:
      - ai-review-data:/data
      - ai-review-work:/work
      # the FIRST start's defaults.yaml; afterwards changes go through the API:
      # - ./defaults.yaml:/seed/defaults.yaml:ro    # and AI_REVIEW_DEFAULTS_FILE=/seed/defaults.yaml in .env.local
    tmpfs:
      - /tmp:size=64m
    ports:
      - "127.0.0.1:8080:8080"     # only the local reverse proxy can reach it
    healthcheck:
      test: ["CMD", "python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/readyz', timeout=5)"]
      interval: 30s
      timeout: 10s
      start_period: 60s
    stop_grace_period: 5m         # a review finishes its current step, then resumes at the next start
    restart: unless-stopped
    mem_reservation: 5g           # 5 reviews and 2 questions at once
    mem_limit: 6656m
    cpus: 4

volumes:
  ai-review-data: {}              # SQLite, active configuration, backups: 2 GiB — snapshot it
  ai-review-work: {}              # one workspace per running review: 6 GiB
```
<!-- generated:file-compose end -->

`.env.example`:

<!-- generated:file-env-example start -->
```sh
# The service's settings and secrets. Copy to .env.local, fill in, `chmod 0400 .env.local`,
# owned by the deploy user. Never commit .env.local.

GITLAB_URL=https://gitlab.example.com
GITLAB_API_TOKEN=                # the bot's token (Developer, scope api)
GITLAB_WEBHOOK_SECRET=           # the secret of the projects' webhooks (ai-review admin webhooks sync)
AI_REVIEW_ADMINS=                # GitLab usernames allowed to use the admin API, comma-separated

# The model's credential, as the defaults.yaml names it (api_key_env), e.g.:
ANTHROPIC_API_KEY=

# Optional:
# AI_REVIEW_DEFAULTS_FILE=/seed/defaults.yaml    # with the volume line in compose.yaml
# LOG_LEVEL=INFO
```
<!-- generated:file-env-example end -->

### Running locally for a trial

Review one MR from your machine without posting anything (`--dry-run` prints the review):

```sh
cp deploy/compose/.env.example .env.local      # fill in GITLAB_URL, GITLAB_API_TOKEN and the model key
docker run --rm --user 10001:10001 --read-only --cap-drop ALL --security-opt no-new-privileges \
  --tmpfs /tmp --tmpfs /work --env-file .env.local \
  registry.example.com/platform/ai-review:1 ai-review run --project group/app --mr 57 --dry-run
```

The image has no entrypoint (CI jobs run scripts in it), so the command starts with `ai-review`.

### Security baseline

Every Tier 2 installation follows these rules; `ai-review serve` checks the first five itself and refuses to
start without them (see [When something goes wrong](#installation-problems)).

- [ ] Runs as user and group 10001, never root (`runAsNonRoot`).
- [ ] Never privileged; no privilege escalation (`allowPrivilegeEscalation: false` / `no-new-privileges`).
- [ ] All Linux capabilities dropped, none added.
- [ ] The default seccomp profile (`RuntimeDefault`).
- [ ] Read-only root filesystem; writable only `/data` (the volume), `/work` (scratch, size-limited) and `/tmp`
  (small, in memory).
- [ ] No host network, PID or IPC namespace; no `hostPath` or Docker-socket mounts; no devices.
- [ ] Kubernetes: no service-account token mounted, no RBAC role.
- [ ] The image pinned by the digest that was scanned.
- [ ] Inbound: only HTTPS from the ingress or reverse proxy; TLS ends there.
- [ ] Outbound: default deny; DNS, GitLab and the hosts in `network.allowed_hosts` only — enforced by the
  platform (NetworkPolicy, egress proxy, firewall), not by the application.
- [ ] CPU, memory and storage requests and limits set (see [Sizing](#sizing)).
- [ ] Exactly one replica.

### Sizing

Rough estimates for MRs of up to ~120 files and repositories up to ~400 MB packed; requests are estimate × 1.5,
limits estimate × 2. A review mostly waits for the model, so CPU stays low.

Tier 2 — the service container, 5 reviews and 2 questions at once:

| Resource | Estimate | Request | Limit |
|---|---|---|---|
| Memory | 300 MB + 5 × 450 MB + 2 × 300 MB ≈ 3.2 GB | 5 GiB | 6.5 GiB |
| CPU | ~1 vCPU sustained, ~2 vCPU peak | 1.5 vCPU | 4 vCPU |
| `/work` scratch | 5 × 500 MB + 2 × 100 MB ≈ 2.7 GB | 6 GiB | 8 GiB |
| `/data` volume | ≈ 1 GB | 2 GiB | — |
| `/tmp` | small | 64 MiB in memory | — |

Tier 1 — one CI job (one review):

| Resource | Estimate | Request | Limit |
|---|---|---|---|
| Memory | ~450 MB | 700 MiB | 1 GiB |
| CPU | ~0.15 vCPU average, 1 peak | 0.25 vCPU | 2 vCPU |
| Workspace | ~500 MB | 1 GiB | 1 GiB |

| Change | Effect |
|---|---|
| `concurrency.max_reviews` up by 1 | + ~0.7 GiB memory request, + ~1.2 GiB `/work` |
| A repository much larger than ~400 MB packed | Raise `review_process.max_workspace_mb` and `/work` |
| Retention longer than 90 days | `/data` grows ~100 MB per extra month at 10 reviews a day |

### Allowed outbound hosts

`network.allowed_hosts` in `defaults.yaml` lists every host the service may call besides GitLab; the platform's
egress rules use the same list. Typical entries per adapter (check your provider's region):

<!-- generated:adapter-hosts start -->
| Adapter | Model API | Also, for keyless authentication |
|---|---|---|
| `anthropic` | api.anthropic.com | — |
| `openai` | api.openai.com · eu.api.openai.com (EU data residency) | — |
| `gemini` | generativelanguage.googleapis.com | — |
| `bedrock` | bedrock-runtime.&lt;region&gt;.amazonaws.com | sts.&lt;region&gt;.amazonaws.com (IRSA / Pod Identity) |
| `azure_openai` | &lt;resource&gt;.openai.azure.com · &lt;resource&gt;.services.ai.azure.com (Foundry) | login.microsoftonline.com (Entra ID) |
| `vertex` | &lt;region&gt;-aiplatform.googleapis.com · aiplatform.googleapis.com (global) | oauth2.googleapis.com · sts.googleapis.com · iamcredentials.googleapis.com |
| `openai_compatible` | &lt;the vLLM server's host&gt; | — |
<!-- generated:adapter-hosts end -->

A secret store is called too: Vault's host, or `secretsmanager.<region>.amazonaws.com` for AWS.

### Verify the installation

- [ ] Tier 2: `curl -fsS https://<the service's host>/readyz` answers `{"status":"ready"}`.
- [ ] Tier 2: `ai-review secrets check` in the service's container prints `ok` for every secret.
- [ ] Tier 2: `ai-review admin configuration get` prints the active `defaults.yaml`.
- [ ] Tier 2: `ai-review admin webhooks sync --dry-run` lists the enabled projects as having the webhook.
- [ ] Open a test MR in an enabled project: the `ai-review` job ends, and the MR has an **AI review** summary
  note.
- [ ] Tier 2: comment `/ai-review` on the MR: the summary note is updated.

### Upgrade, backup, uninstall

| | Helm | Docker Compose | Tier 1 |
|---|---|---|---|
| **Upgrade** | `helm upgrade` with the new digest: the old pod stops first, a running review finishes its step and resumes after the start | A new `AI_REVIEW_IMAGE` digest, `docker compose up -d` | A new image tag in the component's `image` input, a new component release |
| **Backup** | Snapshots of the volume (its storage class) | Snapshots of the `ai-review-data` volume | Nothing: the state is in each MR's summary note |
| **Uninstall** | `helm uninstall ai-review -n ai-review`; the volume is kept on purpose — delete its PVC to remove the data | `docker compose down` (`-v` also deletes the data) | Remove the component from `.gitlab-ci.yml` |

After uninstalling Tier 2, remove the group variable `AI_REVIEW_SERVICE_URL` (the CI jobs then review in the job
again, Tier 1, if the keys are in CI/CD variables) and the projects' webhooks to `/v1/gitlab-events`. The
service's data can be rebuilt: the review state of each MR is in GitLab.

## Configuration

### How configuration works

Three layers, later ones winning:

1. **`defaults.yaml`** — the installation's settings, set by its operators: the model, budgets, network,
   concurrency, and defaults for everything projects may change. Built into the image; Tier 1 replaces it with
   the File variable `AI_REVIEW_DEFAULTS_FILE`, Tier 2 keeps it in the service (seeded from
   `AI_REVIEW_DEFAULTS_FILE` or the chart's `seedDefaults`).
2. **`ai-review-rules.yaml`** in the project's repository — on/off, strictness, components, team rules. It is
   read from the MR's **target branch**, so an MR cannot switch the reviewer on or off for itself.
3. **The MR** — the label `ai-review::skip`, and `/ai-review full` asking for a whole review.

Settings name environment variables, never their values: secrets are never in a YAML file. Check a file before
using it with `ai-review config validate FILE`, and see what an MR gets with
`ai-review config show --project group/app --mr 57`.

### Environment variables and secrets

<!-- generated:env-vars start -->
| Variable | Tier | Required by | Secret | Default | Description |
|---|---|---|---|---|---|
| `GITLAB_URL` | 1 and 2 | `run`, `serve` | — | — | GitLab base URL. |
| `GITLAB_API_TOKEN` | 1 and 2 | `run`, `serve` | yes | — | Bot token: read MRs, post reviews, reply to and resolve its own threads. |
| `GITLAB_READ_TOKEN` | 1 and 2 | — | yes | — | Separate read-only token for cloning; falls back to GITLAB_API_TOKEN. |
| `GITLAB_WEBHOOK_SECRET` | 2 | `serve` | yes | — | Shared secret GitLab sends as X-Gitlab-Token with webhooks. |
| `GITLAB_TOKEN` | 2 | `admin` | yes | — | The operator's own GitLab personal access token for the admin CLI (read_user; api for webhooks sync). |
| `AI_REVIEW_ADMINS` | 2 | `serve` | — | — | Comma-separated GitLab usernames allowed to use the configuration API. |
| `AI_REVIEW_OIDC_ISSUER` | 2 | — | — | — | Issuer of CI ID tokens: GitLab's external URL, when the service reaches GitLab at another address. Default: GITLAB_URL. |
| `AI_REVIEW_OIDC_AUDIENCE` | 2 | — | — | `ai-review` | Expected audience of CI ID tokens. |
| `AI_REVIEW_SERVICE_URL` | 2 | `admin`, `submit` | — | — | URL of the Review Service; setting it in CI variables switches the CI component to Tier 2. |
| `AI_REVIEW_DEFAULTS_FILE` | 1 and 2 | — | — | — | Tier 1: replaces the built-in defaults.yaml. Tier 2: the seed, applied at first start and when it changes. |
| `AI_REVIEW_PROJECT_FILE` | 1 and 2 | — | — | `ai-review-rules.yaml` | Name of the project file in the repository. |
| `AI_REVIEW_DATA_DIR` | 2 | — | — | `/data` | Persistent volume mount point. |
| `AI_REVIEW_WORK_DIR` | 1 and 2 | — | — | `/work` | Scratch directory for workspaces. |
| `AI_REVIEW_ENV_FILE` | developer machines | — | — | — | Path of a .env.local file to load — developer machines only. |
| `AI_REVIEW_ALLOW_UNSANDBOXED` | developer machines | — | — | — | 1: ai-review serve starts outside the hardened container, with warnings — developer machines only, never in an image or a deployment. |
| `LOG_LEVEL` | 1 and 2 | — | — | `INFO` | DEBUG, INFO, WARNING or ERROR. |
| `PORT` | 1 and 2 | — | — | `8080` | Port the service listens on. |
<!-- generated:env-vars end -->

Also: the model key under the name `model.connection.api_key_env` gives (e.g. `ANTHROPIC_API_KEY`), and the
other `*_env` names of the adapter (see [Choosing the model adapter](#choosing-the-model-adapter)); the cloud
SDKs' own variables (`AWS_*`, `GOOGLE_APPLICATION_CREDENTIALS`, `AZURE_*`) are read by their default credential
chains.

#### Secrets of the service

Tier 1 reads its secrets from CI/CD variables and keeps `secrets.provider: environment`. The Tier 2 service
reads them once, at start, from the provider `secrets.provider` names; `ai-review secrets check` does the same
and reports each name. The secrets are exactly `GITLAB_API_TOKEN`, `GITLAB_WEBHOOK_SECRET`, `GITLAB_READ_TOKEN`
(optional) and the model key (none for keyless Bedrock, Vertex, or Azure OpenAI with Entra ID).

| Provider | Where each name is read | Authentication |
|---|---|---|
| `environment` | The environment variable of that name | — |
| `kubernetes` | The file `<directory>/<name>` of a mounted Secret (never mount it with `subPath`) | None: the pod's own volume |
| `vault` | The field `<name>` of the KV version 2 secret `<mount>/data/<path>` (Vault or OpenBao) | The pod's projected service-account token, `kubernetes` or `jwt` auth method; the Vault token is revoked after the read |
| `aws` | The key `<name>` of the JSON object in the secret's `SecretString` (AWS Secrets Manager) | The AWS default credential chain: EKS Pod Identity, IRSA, instance role |

With a provider other than `environment`, a secret that is also set as an environment variable is refused: one
source only. A store that cannot be reached is asked 3 times over about 10 seconds; any other problem stops the
start, with one log line per problem and never a value. A rotated secret is taken by restarting the service.

### `defaults.yaml`

The built-in file:

<!-- generated:file-defaults start -->
```yaml
# Built-in installation settings. Changing a default = editing this file, not code.
# Tier 1: replace it with the File-type CI variable AI_REVIEW_DEFAULTS_FILE.
# Tier 2: the seed of the service's configuration; later changes go through the API.
# Every setting is required: a replacement file must be complete. Check one with: ai-review config validate <file>
version: 1

# ── Model: ONE adapter and model for the whole installation. Names of env vars only — never values.
model:
  adapter: anthropic                # anthropic | openai | gemini | bedrock | azure_openai | vertex | openai_compatible
  model: claude-sonnet-5-5
  verifier_model: claude-sonnet-5-5 # same adapter; may be a different model
  # triage_model: claude-haiku-5-5  # step 2 (triage); same adapter; default: model
  connection:                       # adapter-specific; examples for the other adapters below
    api_key_env: ANTHROPIC_API_KEY
  max_concurrency_per_review: 4
  # openai:            { api_key_env: OPENAI_API_KEY, base_url: "https://eu.api.openai.com/v1" }
  # gemini:            { api_key_env: GEMINI_API_KEY }
  # bedrock:           { region: eu-central-1 }                       # AWS default credential chain
  # azure_openai:      { endpoint_env: AZURE_OPENAI_ENDPOINT, api_key_env: AZURE_OPENAI_API_KEY }
  # vertex:            { project_env: GCP_PROJECT_ID, location: europe-west4 }   # Google default chain
  # openai_compatible: { base_url_env: VLLM_BASE_URL, api_key_env: VLLM_API_KEY,
  #                      capabilities: { tool_calling: true, context_window_tokens: 131072 } }

# ── Outbound hosts besides GitLab
network:
  allowed_hosts:
    - api.anthropic.com

# ── Which projects are reviewed
projects:
  enabled_by_default: false         # false: projects opt in with `enabled: true`; true: projects opt out with `enabled: false`

# ── Token budget. The daily budget applies in Tier 2 only.
budget:
  per_review:   { max_input_tokens: 300000, max_output_tokens: 30000, timeout_min: 30 }
  per_question: { max_input_tokens: 200000, max_output_tokens: 10000, timeout_min: 5 }
  daily:        { max_input_tokens: 10000000, max_output_tokens: 1000000, resets_at: "00:00Z" }

# ── Concurrency and isolation (Tier 2; Tier 1 uses the runner's `limit`)
concurrency:
  max_reviews: 5                    # reviews running at the same time; more wait in the queue
  max_questions: 2                  # /ai-review ask answers running at the same time
review_process:
  max_memory_mb: 1024               # per review process (Tier 2) — stopped and reported if exceeded
  max_workspace_mb: 1024            # per review workspace (both tiers)

# ── Data kept by the service (Tier 2)
retention:
  review_details_days: 90           # step outputs, findings, conversations, question records
  review_records_days: 400          # review rows, attempts, daily usage totals
  backups_kept: 2                   # daily database copies on the volume

# ── Defaults a project may override
triggers:
  pipeline: until_clear             # until_clear | every_push | off
  review_drafts: false
  forks: on_request                 # on_request | auto | off — fork reviews are always advisory

review:
  severity_threshold: high          # findings below this go only into the summary table (blocking ones always get a thread)
  max_inline_comments: 15           # further non-blocking findings go into the summary table
  focus: [security, correctness, api-compatibility]
  max_turns: 12                     # tool rounds of the review agent
  max_file_diff_lines: 1500         # a longer compressed diff of one file is sent as its change-map line only
  max_review_diff_tokens: auto      # the review's first message; auto = half the context window
  investigations: { max_per_review: 8, parallel: 3, max_turns: 8 }   # child agents; max_turns also /ai-review ask
  verify: { max_items_per_call: 10, max_tokens_per_call: 20000 }     # more findings: grouped by file
  scope: { max_expansions: 5 }
  questions: { max_question_chars: 2000, max_answer_chars: 8000, max_conversation_chars: 60000, max_note_chars: 4000 }   # /ai-review ask (Tier 2)

gate:
  mode: blocking                    # blocking | advisory
  fail_on: critical                 # critical | high | medium

ignore:
  - "**/*.lock"
  - "**/generated/**"

# ── Secrets of the service (Tier 2). Tier 1 reads CI/CD variables: keep `environment` there.
secrets:
  provider: environment             # environment | kubernetes | vault | aws
  # kubernetes: { directory: /var/run/secrets/ai-review }                 # a mounted Secret: one file per name
  # vault:      { address: "https://vault.example.com:8200", auth_method: kubernetes, auth_mount: kubernetes,
  #               role: ai-review, token_file: /var/run/secrets/vault/token, mount: secret, path: ai-review }
  # aws:        { region: eu-central-1, secret_id: ai-review/production } # JSON object: one key per name
```
<!-- generated:file-defaults end -->

Every setting (all are required in `defaults.yaml`; *Project may set* means `ai-review-rules.yaml` can override
it):

<!-- generated:settings-defaults start -->
| Setting | Value | Built-in default | Project may set | Description |
|---|---|---|---|---|
| `version` | one of `1` | `1` | yes | Format version of the file; 1. |
| `model` | section |  | — | The one adapter and model of the installation. |
| `model.model` | word (no spaces) | `claude-sonnet-5-5` | — | The model id at the provider, e.g. claude-sonnet-5-5. |
| `model.verifier_model` | word (no spaces) | `claude-sonnet-5-5` | — | The model for the sceptical verification pass; same adapter, may differ. |
| `model.triage_model` | word (no spaces) | — | — | The model for triage, the review's first call; same adapter, may be cheaper. Default: the review model. |
| `model.max_concurrency_per_review` | whole number &gt; 0 | `4` | — | LLM calls one review may have in flight at the same time. |
| `model.context_window_tokens` | whole number &gt; 0 | — | — | Context window of the model in tokens; review.max_review_diff_tokens: auto is half of it. Default 128000 for hosted models; openai_compatible sets it in connection.capabilities. |
| `model.max_output_tokens` | whole number &gt; 0 | — | — | Most output tokens the model can produce in one answer; default 16384. |
| `model.adapter` | one of `"anthropic"`, `"openai"`, `"gemini"`, `"bedrock"`, `"azure_openai"`, `"vertex"`, `"openai_compatible"` | `anthropic` | — | Which access route to the model this installation uses. |
| `model.connection` | section |  | — | The chosen adapter's settings: see below. |
| `network` | section |  | — | Outbound network settings. |
| `network.allowed_hosts` | list of host name | `["api.anthropic.com"]` | — | Hosts the container may call besides GitLab; must include the model endpoint. The platform's egress rules (NetworkPolicy, proxy, firewall) allow the same list. |
| `projects` | section |  | — | Which projects are reviewed. |
| `projects.enabled_by_default` | `true` or `false` | `false` | — | false: projects opt in with `enabled: true`; true: projects opt out with `enabled: false`. |
| `budget` | section |  | — | Token and time budgets. |
| `budget.per_review` | section |  | — | Limits of one review. |
| `budget.per_review.max_input_tokens` | whole number &gt; 0 | `300000` | — | Input tokens one job may use. |
| `budget.per_review.max_output_tokens` | whole number &gt; 0 | `30000` | — | Output tokens one job may use. |
| `budget.per_review.timeout_min` | whole number &gt; 0 | `30` | — | Minutes one job may run. |
| `budget.per_question` | section |  | — | Limits of one /ai-review ask answer. |
| `budget.per_question.max_input_tokens` | whole number &gt; 0 | `200000` | — | Input tokens one job may use. |
| `budget.per_question.max_output_tokens` | whole number &gt; 0 | `10000` | — | Output tokens one job may use. |
| `budget.per_question.timeout_min` | whole number &gt; 0 | `5` | — | Minutes one job may run. |
| `budget.daily` | section |  | — | Limits of one day, Tier 2 only. |
| `budget.daily.max_input_tokens` | whole number &gt; 0 | `10000000` | — | Input tokens all jobs together may use per day (Tier 2). |
| `budget.daily.max_output_tokens` | whole number &gt; 0 | `1000000` | — | Output tokens all jobs together may use per day (Tier 2). |
| `budget.daily.resets_at` | UTC time, quoted: "HH:MMZ" | `00:00Z` | — | UTC time the day's budget resets and housekeeping runs, e.g. "00:00Z". |
| `concurrency` | section |  | — | How many jobs run at the same time (Tier 2). |
| `concurrency.max_reviews` | whole number &gt; 0 | `5` | — | Reviews running at the same time (Tier 2); more wait in the queue. |
| `concurrency.max_questions` | whole number &gt; 0 | `2` | — | Question answers running at the same time (Tier 2). |
| `review_process` | section |  | — | Limits of each review process. |
| `review_process.max_memory_mb` | whole number &gt; 0 | `1024` | — | Memory limit of one review process (Tier 2), in MB. |
| `review_process.max_workspace_mb` | whole number &gt; 0 | `1024` | — | Size limit of one review workspace, in MB. |
| `retention` | section |  | — | How long the service keeps data (Tier 2). |
| `retention.review_details_days` | whole number &gt; 0 | `90` | — | Days step outputs, findings, conversations and question records are kept (Tier 2). |
| `retention.review_records_days` | whole number &gt; 0 | `400` | — | Days review rows, attempts and daily usage totals are kept (Tier 2). |
| `retention.backups_kept` | whole number ≥ 0 | `2` | — | Daily database copies kept on the volume (Tier 2). |
| `triggers` | section |  | yes | When reviews run; projects may override. |
| `triggers.pipeline` | one of `"until_clear"`, `"every_push"`, `"off"` | `until_clear` | yes | until_clear: review the first pipeline and while blocked; every_push; off. |
| `triggers.review_drafts` | `true` or `false` | `false` | yes | Review draft MRs; false: the gate job fails on a draft. |
| `triggers.forks` | one of `"on_request"`, `"auto"`, `"off"` | `on_request` | yes | MRs from forks: on_request, auto or off; always advisory. |
| `review` | section |  | yes | How reviews are done; projects may override. |
| `review.severity_threshold` | one of `"critical"`, `"high"`, `"medium"`, `"low"` | `high` | yes | Findings below this only appear in the summary table; blocking findings always get a thread. |
| `review.max_inline_comments` | whole number ≥ 0 | `15` | yes | Threads per review for non-blocking findings; further ones go to the summary table. |
| `review.focus` | list of word (no spaces) | `["security", "correctness", "api-compatibility"]` | yes | What the review concentrates on, e.g. security, correctness. |
| `review.max_turns` | whole number &gt; 0 | `12` | yes | Tool rounds of the review agent before it must submit. |
| `review.max_file_diff_lines` | whole number &gt; 0 | `1500` | yes | A file whose compressed diff is longer is sent as its change-map line only; the model can fetch its hunks. |
| `review.max_review_diff_tokens` | `auto` or a whole number &gt; 0 | `auto` | yes | The review's first message (focus hunks and their context); auto = half the model's context window. Larger: the riskiest hunks first, the review partial. |
| `review.investigations` | section |  | yes | Child agents of the review. |
| `review.investigations.max_per_review` | whole number ≥ 0 | `8` | yes | Child agents one review may start to answer a question from the code; 0: none. |
| `review.investigations.parallel` | whole number &gt; 0 | `3` | yes | Child agents running at the same time within one review. |
| `review.investigations.max_turns` | whole number &gt; 0 | `8` | yes | Tool rounds of one child agent (and of an /ai-review ask answer) before it must answer. |
| `review.verify` | section |  | yes | How findings are grouped for verification. |
| `review.verify.max_items_per_call` | whole number &gt; 0 | `10` | yes | Findings checked in one verification call; more are grouped by file into several calls. |
| `review.verify.max_tokens_per_call` | whole number &gt; 0 | `20000` | yes | Size of one verification call's findings and code. |
| `review.scope` | section |  | yes | Limits of reading outside the MR. |
| `review.scope.max_expansions` | whole number ≥ 0 | `5` | yes | Times the model may read outside the scope in one review. |
| `review.questions` | section |  | yes | Limits of /ai-review ask questions and answers (Tier 2). |
| `review.questions.max_question_chars` | whole number &gt; 0, ≤ 1000000 | `2000` | yes | Longest /ai-review ask question accepted; a longer one gets a reply saying so. |
| `review.questions.max_answer_chars` | whole number &gt; 0, ≤ 1000000 | `8000` | yes | Longest answer posted; the model is told, and a longer one is cut. |
| `review.questions.max_conversation_chars` | whole number &gt; 0, ≤ 1000000 | `60000` | yes | The MR's conversation sent with a question; the parts nearest the question are kept. |
| `review.questions.max_note_chars` | whole number &gt; 0, ≤ 1000000 | `4000` | yes | One note within that conversation; a longer note is cut. |
| `gate` | section |  | yes | When the pipeline is blocked; projects may override. |
| `gate.mode` | one of `"blocking"`, `"advisory"` | `blocking` | yes | blocking: an open finding at or above fail_on fails the pipeline. |
| `gate.fail_on` | one of `"critical"`, `"high"`, `"medium"` | `critical` | yes | Lowest severity that blocks the pipeline. |
| `ignore` | list of path pattern | `["**/*.lock", "**/generated/**"]` | yes | Path patterns never reviewed; a project's own list replaces this one. |
| `secrets` | section |  | — | Where the service reads its secrets (Tier 2). |
| `secrets.provider` | one of `"environment"`, `"kubernetes"`, `"vault"`, `"aws"` | `environment` | — | Where the service reads its secrets at start (Tier 2): environment variables, a mounted Kubernetes Secret, Vault/OpenBao, or AWS Secrets Manager. |
| `secrets.kubernetes` | section |  | — | Settings of the kubernetes provider. |
| `secrets.kubernetes.directory` | absolute path | — | — | Where the Kubernetes Secret is mounted as a volume: one file per secret name. |
| `secrets.vault` | section |  | — | Settings of the vault provider. |
| `secrets.vault.address` | URL | — | — | Vault or OpenBao address, e.g. https://vault.example.com:8200. |
| `secrets.vault.auth_method` | one of `"kubernetes"`, `"jwt"` | — | — | How the service logs in: both send the pod's service-account token and the role. |
| `secrets.vault.auth_mount` | path | — | — | Path the auth method is mounted at, e.g. kubernetes. |
| `secrets.vault.role` | text | — | — | The Vault role bound to the service's service account. |
| `secrets.vault.token_file` | absolute path | — | — | The projected service-account token, e.g. /var/run/secrets/vault/token. |
| `secrets.vault.mount` | path | — | — | The KV version 2 secrets engine's mount, e.g. secret. |
| `secrets.vault.path` | path | — | — | The KV secret holding one field per secret name, e.g. ai-review. |
| `secrets.vault.namespace` | text | — | — | Vault Enterprise / OpenBao namespace. |
| `secrets.vault.ca_file` | absolute path | — | — | CA certificate file for the Vault address (PEM). |
| `secrets.aws` | section |  | — | Settings of the aws provider. |
| `secrets.aws.region` | AWS region | — | — | AWS region of the secret; credentials come from the AWS default chain. |
| `secrets.aws.secret_id` | text | — | — | Name or ARN of the secret; its value is a JSON object with one key per secret name. |
| `secrets.aws.endpoint` | URL | — | — | Replaces https://secretsmanager.&lt;region&gt;.amazonaws.com (a VPC endpoint; tests). |
<!-- generated:settings-defaults end -->

### Choosing the model adapter

One adapter per installation, in `model.adapter`, with its settings under `model.connection`. Its endpoint's
host must be in `network.allowed_hosts`.

<!-- generated:adapter-settings start -->
#### `anthropic`

Credentials: API key (env).

| Setting | Value | Required | Description |
|---|---|---|---|
| `model.connection.api_key_env` | environment variable name | yes | Environment variable holding the Anthropic API key. |
| `model.connection.base_url` | URL | no | Replaces the provider's endpoint, e.g. for a proxy or an emulator in tests; its host must be in network.allowed_hosts. Default https://api.anthropic.com. |

#### `openai`

Credentials: API key (env).

| Setting | Value | Required | Description |
|---|---|---|---|
| `model.connection.api_key_env` | environment variable name | yes | Environment variable holding the OpenAI API key. |
| `model.connection.base_url` | URL | no | API base URL, e.g. https://eu.api.openai.com/v1 for EU data residency; default https://api.openai.com/v1. Replaces the provider's endpoint, e.g. for a proxy or an emulator in tests; its host must be in network.allowed_hosts. |

#### `gemini`

Credentials: API key (env).

| Setting | Value | Required | Description |
|---|---|---|---|
| `model.connection.api_key_env` | environment variable name | yes | Environment variable holding the Gemini API key (paid tier). |
| `model.connection.base_url` | URL | no | Replaces the provider's endpoint, e.g. for a proxy or an emulator in tests; its host must be in network.allowed_hosts. Default https://generativelanguage.googleapis.com. |

#### `bedrock`

Credentials: AWS default chain: IRSA / EKS Pod Identity, instance role, env keys.

| Setting | Value | Required | Description |
|---|---|---|---|
| `model.connection.region` | AWS region | yes | AWS region of the Bedrock endpoint; credentials come from the AWS default chain. |
| `model.connection.base_url` | URL | no | Replaces the provider's endpoint, e.g. for a proxy or an emulator in tests; its host must be in network.allowed_hosts. Default https://bedrock-runtime.&lt;region&gt;.amazonaws.com. |

#### `azure_openai`

Credentials: API key (env), or Entra ID default chain.

| Setting | Value | Required | Description |
|---|---|---|---|
| `model.connection.endpoint_env` | environment variable name | yes | Environment variable holding the Azure OpenAI endpoint URL (https://&lt;resource&gt;.openai.azure.com). |
| `model.connection.api_key_env` | environment variable name | no | Environment variable holding the API key; omit to use Entra ID. |
| `model.connection.entra_scope` | URL | no | Entra ID token scope when no API key is used; default https://cognitiveservices.azure.com/.default (some Microsoft pages show https://ai.azure.com/.default). |

#### `vertex`

Credentials: Google default chain: Workload Identity Federation, service account, ADC.

| Setting | Value | Required | Description |
|---|---|---|---|
| `model.connection.project_env` | environment variable name | yes | Environment variable holding the Google Cloud project id. |
| `model.connection.location` | Google Cloud location | yes | Vertex AI location, e.g. europe-west4, or global. |
| `model.connection.base_url` | URL | no | Replaces the provider's endpoint, e.g. for a proxy or an emulator in tests; its host must be in network.allowed_hosts. Default https://&lt;location&gt;-aiplatform.googleapis.com. |

#### `openai_compatible`

Credentials: optional bearer key (env).

| Setting | Value | Required | Description |
|---|---|---|---|
| `model.connection.base_url_env` | environment variable name | yes | Environment variable holding the server's base URL, e.g. https://vllm.internal.example.com/v1. |
| `model.connection.api_key_env` | environment variable name | no | Environment variable holding an optional bearer key. |
| `model.connection.capabilities` | section | yes | What the served model can do; an on-premises server cannot be asked. |
| `model.connection.capabilities.tool_calling` | `true` or `false` | yes | Whether the server supports tool calling; must be true. |
| `model.connection.capabilities.context_window_tokens` | whole number &gt; 0 | yes | Context window of the served model, in tokens. |
<!-- generated:adapter-settings end -->

### Changing settings without redeploying (Tier 2)

The service keeps `defaults.yaml` as numbered revisions. Administrators — the GitLab users named in
`AI_REVIEW_ADMINS` — change it from their own machine with their own GitLab token (`GITLAB_TOKEN`, scope
`read_user`) and `AI_REVIEW_SERVICE_URL`:

```sh
ai-review admin configuration get --output defaults.yaml    # its first line names the revision
# edit defaults.yaml
ai-review config validate defaults.yaml
ai-review admin configuration set defaults.yaml --wait      # checked, then the service restarts with it
ai-review admin configuration revisions                     # the history
```

`set` sends the revision the file came from, so a change someone else made meanwhile is not overwritten. The
service checks the new file (schema, secrets, model variables) before it accepts it, and restarts with it; if
the start fails, the revision is rejected and the previous one runs again (`set --wait` exits 1 and says why).
A changed seed file (Helm `seedDefaults`, `AI_REVIEW_DEFAULTS_FILE`) becomes a new revision at the next start;
an unchanged one does nothing, so a restart never undoes a change made through the API.

### Comment webhooks

GitLab sends `/ai-review` comments to the service through a webhook in each project (GitLab Free has no group
webhooks for comments). An administrator creates the missing ones, with their own token (scope `api`,
Maintainer of the projects), `GITLAB_URL`, `GITLAB_WEBHOOK_SECRET` and `AI_REVIEW_SERVICE_URL`:

```sh
ai-review admin webhooks sync --dry-run      # what it would do
ai-review admin webhooks sync                # optionally --group platform
```

It adds the webhook to every enabled project (`enabled: true`, or nothing while `projects.enabled_by_default`
is true) and skips projects with `external_processing: forbidden`. Run it again whenever projects are enabled,
by hand or from a scheduled pipeline. Without the webhook a project still gets gate reviews; only comments do
nothing.

A comment posted while the service was down is not delivered again by GitLab: a Maintainer resends it from the
webhook's **Recent events**, or the user comments again. A question is answered anyway at the MR's next pipeline
or comment.

### Project settings: `ai-review-rules.yaml`

The file lives in the repository root and is read from the MR's target branch; every setting is optional. Unless
the installation reviews all projects (`projects.enabled_by_default: true`), a project opts in with
`enabled: true`.

```yaml
version: 1

enabled: true                        # kill switch: false stops all AI reviews of this project
external_processing: allowed         # forbidden: code may not leave the company — never reviewed

triggers:
  pipeline: until_clear              # until_clear | every_push | off

review:
  severity_threshold: high

gate:
  mode: blocking                     # blocking | advisory
  fail_on: critical                  # critical | high | medium

components:                          # recommended for monorepos
  - name: data-pipeline
    paths: ["services/pipeline/**"]
    depends_on: [shared-schemas]
  - name: shared-schemas
    paths: ["libs/schemas/**"]

ignore:
  - "docs/**"

instructions: |
  ## Must flag (critical)
  - SQL built by string concatenation.
  ## Never flag
  - Formatting and import order — the linter owns this.
```

<!-- generated:settings-project start -->
| Setting | Value | Description |
|---|---|---|
| `version` | one of `1` | Format version of the file; 1. |
| `enabled` | `true` or `false` | Kill switch; when absent, projects.enabled_by_default of the installation applies. |
| `external_processing` | one of `"allowed"`, `"forbidden"` | forbidden: the code may not leave the company — the project is never reviewed. |
| `triggers` | section | Overrides of the installation's triggers. |
| `triggers.pipeline` | one of `"until_clear"`, `"every_push"`, `"off"` | until_clear: review the first pipeline and while blocked; every_push; off. |
| `triggers.review_drafts` | `true` or `false` | Review draft MRs; false: the gate job fails on a draft. |
| `triggers.forks` | one of `"on_request"`, `"auto"`, `"off"` | MRs from forks: on_request, auto or off; always advisory. |
| `review` | section | Overrides of the installation's review settings. |
| `review.severity_threshold` | one of `"critical"`, `"high"`, `"medium"`, `"low"` | Findings below this only appear in the summary table; blocking findings always get a thread. |
| `review.max_inline_comments` | whole number ≥ 0 | Threads per review for non-blocking findings; further ones go to the summary table. |
| `review.focus` | list of word (no spaces) | What the review concentrates on, e.g. security, correctness. |
| `review.max_turns` | whole number &gt; 0 | Tool rounds of the review agent before it must submit. |
| `review.max_file_diff_lines` | whole number &gt; 0 | A file whose compressed diff is longer is sent as its change-map line only; the model can fetch its hunks. |
| `review.max_review_diff_tokens` | `auto` or a whole number &gt; 0 | The review's first message (focus hunks and their context); auto = half the model's context window. Larger: the riskiest hunks first, the review partial. |
| `review.investigations` | section | Child agents of the review. |
| `review.investigations.max_per_review` | whole number ≥ 0 | Child agents one review may start to answer a question from the code; 0: none. |
| `review.investigations.parallel` | whole number &gt; 0 | Child agents running at the same time within one review. |
| `review.investigations.max_turns` | whole number &gt; 0 | Tool rounds of one child agent (and of an /ai-review ask answer) before it must answer. |
| `review.verify` | section | How findings are grouped for verification. |
| `review.verify.max_items_per_call` | whole number &gt; 0 | Findings checked in one verification call; more are grouped by file into several calls. |
| `review.verify.max_tokens_per_call` | whole number &gt; 0 | Size of one verification call's findings and code. |
| `review.scope` | section | Limits of reading outside the MR. |
| `review.scope.max_expansions` | whole number ≥ 0 | Times the model may read outside the scope in one review. |
| `review.questions` | section | Limits of /ai-review ask questions and answers (Tier 2). |
| `review.questions.max_question_chars` | whole number &gt; 0, ≤ 1000000 | Longest /ai-review ask question accepted; a longer one gets a reply saying so. |
| `review.questions.max_answer_chars` | whole number &gt; 0, ≤ 1000000 | Longest answer posted; the model is told, and a longer one is cut. |
| `review.questions.max_conversation_chars` | whole number &gt; 0, ≤ 1000000 | The MR's conversation sent with a question; the parts nearest the question are kept. |
| `review.questions.max_note_chars` | whole number &gt; 0, ≤ 1000000 | One note within that conversation; a longer note is cut. |
| `gate` | section | Overrides of the installation's gate settings. |
| `gate.mode` | one of `"blocking"`, `"advisory"` | blocking: an open finding at or above fail_on fails the pipeline. |
| `gate.fail_on` | one of `"critical"`, `"high"`, `"medium"` | Lowest severity that blocks the pipeline. |
| `components` | list of section | Which parts of a monorepo exist and depend on each other; triage uses it to find what an MR affects. Recommended for monorepos. |
| `components[].name` | word (no spaces) | Component name, unique in the file. |
| `components[].paths` | list of path pattern | Path patterns of the component's files; at least one. |
| `components[].depends_on` | list of word (no spaces) | Components this one uses; a change there pulls this one into the scope. |
| `instructions` | text, at most 20000 characters | Plain-language team rules given to the reviewer. |
| `ignore` | list of path pattern | Path patterns never reviewed; replaces the installation's list. |
<!-- generated:settings-project end -->

### Common tasks

For operators:

| Task | Tier 1 | Tier 2 |
|---|---|---|
| Raise the daily budget | — (the provider's spend limit) | Edit `budget.daily`, then `ai-review admin configuration set` |
| Raise the per-review limit or time limit | Edit `budget.per_review` in the File variable (and the component's `timeout` input) | Edit `budget.per_review`, then `configuration set` |
| Change the model (same adapter) | Edit `model.model` in the File variable | Edit `model.model`, then `configuration set` |
| Switch to another adapter | Add its CI/CD variable; edit `model` and `network.allowed_hosts` | Add its secret and redeploy; then edit `model` and `network.allowed_hosts`, `configuration set` |
| Review all projects unless they opt out | `projects.enabled_by_default: true` | The same, `configuration set` |
| Lower the load on a rate-limited provider | `review.investigations.parallel`; the runner's `limit` | `concurrency.max_reviews` and/or `review.investigations.parallel` |
| Allow more reviews at the same time | Raise the runner's `limit` and resources | Raise `concurrency.max_reviews`; resize the container first (see [Sizing](#sizing)) |
| Rotate a secret | Update the CI/CD variable | Update the secret store, restart the service |

For project teams:

| Task | How |
|---|---|
| Make the AI review advisory only | `gate.mode: advisory` |
| Fail on high as well as critical | `gate.fail_on: high` |
| Review and gate every push | `triggers.pipeline: every_push` (more tokens) |
| Stop AI reviews of this project now | `enabled: false` |
| Code must not leave the company | `external_processing: forbidden` — never reviewed |
| Skip unaffected parts of a monorepo | Fill in `components` |
| Add a team rule | A line in `instructions` |
| Skip one MR | The label `ai-review::skip` |
| Accept a finding (false positive, accepted risk) | Resolve its thread, then rerun the pipeline |
| A review without waiting for a pipeline | The manual job "ai-review: review now", or comment `/ai-review` (Tier 2) — never blocks |

## Using it in a merge request

**When it runs.** The `ai-review` job of the MR's pipeline asks for a *gate check*. The first pipeline of a ready
MR gets a full review. If a blocking finding is open, the MR is **blocked** and the pipeline fails; later
pipelines re-review — recheck the open findings and review the new commits — until none is open, and then the
gate is **clear**. While it is clear, later commits are not reviewed automatically (`triggers.pipeline:
until_clear`); ask for a review when you want one, or set `every_push`. A Retry of the job, or a rerun without
new commits, reuses the commit's outcome without a new review.

**What blocks.** A *blocking finding* is a finding at or above `gate.fail_on` (default: critical) whose thread is
unresolved. Every finding that can block gets its own thread. A thread stops blocking when the reviewer sees the
problem is gone and resolves it ("✅ Fixed in …"), or when a person **resolves or deletes** it — that person
accepts the finding, as with a human reviewer's thread. With `gate.mode: advisory` nothing blocks. Whether open
threads stop the merge is the project's own GitLab setting, *All threads must be resolved*.

**Threads are updated, never repeated.** A finding keeps its thread across reviews; fixed findings are resolved
by the reviewer, findings in deleted code are closed as "No longer applies", and a person's resolved thread
stays resolved.

**Drafts.** With `triggers.review_drafts: false` (the default) the job fails on a draft MR — marking an MR ready
does not start a pipeline, so without it an MR could be merged unreviewed. Mark it ready, then rerun the
pipeline.

**Forks.** A fork MR's pipeline runs the fork's own CI file, so the gate cannot be enforced for forks: fork
reviews are advisory. With `triggers.forks: on_request` (the default) a member with Developer access comments
`/ai-review` (Tier 2); Tier 1 does not review fork MRs.

**On demand** — never blocks, never changes the gate:

| How | What it does | Tier |
|---|---|---|
| The manual job **"ai-review: review now"** | Recheck the open findings and review the commits since the last review | 1 and 2 |
| Comment `/ai-review` | The same | 2 |
| Comment `/ai-review full` | Review the whole MR again | 2 |
| Comment `/ai-review retry` | Continue the last failed or partial review from the step that failed | 2 |
| Comment `/ai-review ask <question>` | An answer under the comment, from the MR's code and review | 2 |

Commands and questions need the Developer role or higher in the project.

**What the gate cannot enforce.** The gate is a job in the MR's own pipeline, defined by the CI file of the MR's
branch: anyone who can push a branch can remove that job there, or set the `ai-review::skip` label. This is
true of every CI check on GitLab Free; the gate guards against mistakes, not sabotage. Teams that need more can
keep the CI configuration in a separate, protected project, or use GitLab Ultimate's pipeline execution
policies.

## When something goes wrong

A system error never fails the pipeline: the job exits `2`, which the component allows to fail, so the pipeline
passes with a warning. The gate does not change, so the next pipeline — or Retry on the job — simply asks
again. Every message the reviewer shows in an MR or a job log:

<!-- generated:messages start -->
| Id | Message | What it means | What to do |
|---|---|---|---|
| `failure.service_unreachable` | AI review service is unreachable (&lt;detail&gt;). Your pipeline is not blocked by this. | Tier 2: the CI job could not reach the Review Service. Nothing was reviewed; the gate did not change. | Press Retry on the job once the service is back. Operators: check the service's /readyz. |
| `failure.provider_unavailable` | ⚠️ AI review could not finish: the model provider (&lt;provider&gt;) was unavailable during step '&lt;step&gt;'&lt;batch&gt;. | The model provider kept failing (4 attempts) during the named step. The gate did not change. | Tier 2: comment `/ai-review retry` or press Retry on the job — the review resumes after its last saved step. Tier 1: press Retry on the job, or run the manual job. |
| `failure.rate_limited` | ⚠️ AI review could not finish: the model provider (&lt;provider&gt;) kept rate-limiting it during step '&lt;step&gt;'&lt;batch&gt;. Retry later. | The provider rate-limited the review for longer than it waits. | Retry later. Tier 2: comment `/ai-review retry` or press Retry on the job — the review resumes after its last saved step. If it repeats, operators lower concurrency.max_reviews or review.investigations.parallel. |
| `failure.quota_exhausted` | ⚠️ AI review not finished: the account's quota with &lt;provider&gt; is used up. Ask the team that operates AI review to raise it. | The account's quota or spend limit with the provider is used up. | Operators raise the quota at the provider; then retry. |
| `failure.misconfigured` | ⚠️ AI review is misconfigured: &lt;provider&gt; rejected the credentials. | The provider rejected the credentials, or the model is not enabled for the account; also when GitLab rejects the bot's token. | Operators fix the key, the role or the model access; then retry. |
| `failure.review_limit` | ◐ Partial review: the &lt;limit&gt; was reached.&lt;not_reviewed&gt;&lt;unverified&gt; | Partial review: the per-review token or time limit was reached. Findings confirmed so far are published; the message names what was not read closely or not verified. | Tier 2: `/ai-review retry` reviews again, reusing the saved steps. Tier 1: run the manual job. Operators can raise budget.per_review. |
| `failure.review_too_large` | ◐ Partial review: the merge request is too large to read whole.&lt;not_reviewed&gt;&lt;unverified&gt; | Partial review: the MR is too large to read whole within the model's context; the riskiest parts were reviewed. | Split the MR, or ask the operators about review.max_review_diff_tokens and the model's context window. |
| `failure.review_limit_unknown` | ◐ Partial review: the review reached its token or time limit before it finished. | Partial review: a limit was reached before the review finished. | As for a partial review: retry, or ask the operators to raise budget.per_review. |
| `failure.daily_budget` | ⏸ AI review not started: today's token budget is used up. It resets at &lt;detail&gt;. | Tier 2: the installation's daily token budget is used up; the review did not start. | Comment `/ai-review` or run the manual job after the reset time, or ask the operators to raise budget.daily. |
| `failure.internal` | ⚠️ AI review failed with an internal error in step '&lt;step&gt;' (reference &lt;reference&gt;). Retrying may help; if it fails again, report the reference. | A bug in the reviewer. The reference finds the full error in the service's or the job's log. | Retry. If it fails again, give the reference to the operators. |
| `failure.invalid_model_output` | ⚠️ AI review failed in step '&lt;step&gt;'&lt;batch&gt;: the model's answer did not have the required format (reference &lt;reference&gt;). | The model's answer did not have the required format even after corrections, or the model refused or never submitted its result. | Retry — answers vary between runs. If it repeats, the operators check the model choice. |
| `failure.invalid_project_file` | ⚠️ AI review not run: &lt;detail&gt;. | The project's ai-review-rules.yaml on the target branch does not validate; the message names the line and the setting. The pipeline passes with a warning. | Fix the file on the target branch (check it with `ai-review config validate`), then rerun the pipeline. |
| `failure.analyser_reports_unavailable` | ⚠️ AI review not run: &lt;detail&gt;. The code is not sent to the model unscanned; rerun the pipeline so secret detection runs again. | The pipeline's secret-detection report cannot be read (expired, too large or not JSON), so the code is not sent to the model. | Rerun the pipeline, so secret detection runs again. |
| `failure.gitlab_unavailable` | ⚠️ AI review could not finish: GitLab did not answer during step '&lt;step&gt;'. Your pipeline is not blocked by this. | GitLab did not answer while the reviewer cloned the code or published the review. | Retry the job. Tier 2 resumes at the publish step; threads are never posted twice. |
| `failure.process_crashed` | ⚠️ AI review stopped in step '&lt;step&gt;'&lt;batch&gt;: its process crashed. Other reviews are not affected. | Tier 2: the review's own process stopped unexpectedly; other reviews go on. | `/ai-review retry` resumes after the last saved step. If it repeats, tell the operators. |
| `failure.memory_limit` | ⚠️ AI review stopped in step '&lt;step&gt;'&lt;batch&gt;: it exceeded its memory limit. Other reviews are not affected. | Tier 2: the review's process needed more memory than review_process.max_memory_mb. | `/ai-review retry`. If it repeats, the operators raise review_process.max_memory_mb and the container's memory. |
| `failure.workspace_limit` | ⚠️ AI review stopped in step '&lt;step&gt;'&lt;batch&gt;: the repository is larger than its workspace limit. Other reviews are not affected. | The repository's checkout is larger than review_process.max_workspace_mb. | The operators raise review_process.max_workspace_mb and the /work volume; then rerun. |
| `failure.still_running` | AI review is still running (&lt;detail&gt;). The result will appear in this MR; press Retry on this job to apply its verdict. | Tier 2: the job's time ran out before the review finished; the review goes on in the service. | When the summary note shows the result, press Retry on the job: it applies the verdict without a new review. |
| `job.time_limit` | ⚠️ AI review stopped 2 minutes before the CI job's time limit (reference &lt;reference&gt;). Your pipeline is not blocked by this; rerun the job, or raise the component's timeout input. | Tier 1: the job stopped itself 2 minutes before its CI time limit, so a timeout cannot fail the pipeline. | Rerun the job, or raise the component's timeout input together with budget.per_review.timeout_min. |
| `gate.forbidden` | AI review is not allowed for this project. | The project's file says external_processing: forbidden — its code is never sent to a model. | Nothing. To allow reviews, change the setting on the target branch. |
| `gate.disabled` | AI review is not enabled for this project. | The project is not enabled: `enabled: false`, or no setting while the installation's projects.enabled_by_default is false. | To turn reviews on, add `enabled: true` to ai-review-rules.yaml on the target branch. |
| `gate.pipeline_off` | AI review does not run in pipelines of this project (triggers.pipeline: off); run the manual job to ask for a review. | triggers.pipeline is off: pipelines never review or block. | Run the manual job "ai-review: review now", or comment `/ai-review` (Tier 2). |
| `gate.superseded` | This pipeline is not for the MR's latest commit; the newer pipeline decides. | A newer commit was pushed; that commit's pipeline decides the gate. | Nothing. |
| `gate.skipped` | AI review skipped: this MR has the label ai-review::skip. | The MR has the label ai-review::skip: the gate passes without a review, and the gate state does not change. | Remove the label; the next pipeline reviews the MR as before. |
| `gate.fork_on_request` | MRs from forks are reviewed on request: a member of this project with Developer access comments /ai-review. | An MR from a fork, with triggers.forks: on_request. Fork reviews never block. | A member of the project with Developer access comments `/ai-review` (Tier 2). |
| `gate.fork_off` | MRs from forks are not reviewed in this project. | An MR from a fork, with triggers.forks: off. | Nothing; for forks the maintainers' review is the gate. |
| `gate.draft` | This MR is a draft: the AI review runs when it is ready. Mark it ready, then rerun the pipeline. | Draft MRs are not reviewed (triggers.review_drafts: false). The job fails because marking an MR ready does not start a pipeline. | Mark the MR ready, then rerun the pipeline. |
| `gate.reused` | This commit was already checked by AI review: &lt;outcome&gt;. | The same commit was already checked (Retry, or a rerun without new commits): its outcome counts again, without a review. | Push a fix, or resolve the blocking threads you accept and rerun the pipeline. |
| `gate.not_needed` | AI review already passed for this MR; later commits are reviewed on request. | The gate is clear; with triggers.pipeline: until_clear, later commits are not reviewed automatically. | For a review of the new commits run the manual job, or comment `/ai-review` (Tier 2); neither blocks. |
| `verdict.blocked` | ❌ &lt;count&gt; blocking issue&lt;plural&gt; — pipeline failed (gate.mode: blocking, gate.fail_on: &lt;fail_on&gt;) | Blocking findings are open: findings at or above gate.fail_on whose threads are unresolved. The pipeline fails. | Fix them and push — the next pipeline re-reviews — or resolve the threads you accept and rerun the pipeline. |
| `verdict.commented` | 💬 Findings posted; none blocks the pipeline&lt;advisory&gt;. | Findings were posted; none blocks the pipeline. | Read the threads and resolve them, as with a human reviewer. |
| `verdict.passed` | ✅ No findings at or above &lt;threshold&gt;. | No finding at or above the threshold. | Nothing. |
| `verdict.advisory` | 💬 Advisory review: it never blocks the pipeline and does not change the gate. | An advisory review (gate.mode: advisory, an MR from a fork, or an on-demand review): it never blocks and does not change the gate. | Read the threads. |
| `command.refused` | Only members of this project with the Developer role or higher can use the `ai-review` commands. | Only members with the Developer role or higher may use the `/ai-review` commands. | Ask a project member to comment. |
| `command.help` | Unknown `ai-review` command. Comment one of: `/ai-review` (review the commits since the last review), `/ai-review full` (review the whole MR), `/ai-review retry` (continue the last failed or partial review), `/ai-review ask <question>`. | The comment starts with /ai-review but is not a known command. | Use one of the commands the message lists. |
| `command.nothing_to_retry` | Nothing to retry: the last AI review of this MR did not fail. | `/ai-review retry` continues a failed or partial review; the last review did neither. | Comment `/ai-review` to review the new commits instead. |
| `command.already_running` | An AI review of this MR is already running; its result will appear here. | A review of this MR is running; a second one is not started. | Wait for its result in the MR. |
| `command.stale` | This MR changed while the request was made; comment again to review the new commits. | New commits arrived while the request was being made. | Comment again to review the new commits. |
| `question.empty` | Ask a question after `/ai-review ask`, for example: `/ai-review ask is this migration reversible?` | `/ai-review ask` without a question. | Write the question after `/ai-review ask`. |
| `question.too_long` | This question is too long for the AI (&lt;length&gt; characters; at most &lt;limit&gt;). | The question is longer than review.questions.max_question_chars. | Ask a shorter question. |
| `question.footer` | &lt;sub&gt;🤖 AI answer (&lt;model&gt;) — it can be wrong; check before you rely on it.&lt;/sub&gt; | Under every answer: answers come from the model and can be wrong. | Check the answer before you rely on it. |
| `question.failed` | ⚠️ The AI could not answer this question: &lt;reason&gt;. Reference: `<reference>`. | The question could not be answered; the reason says why (a limit, the provider, the secret report). | Ask again later; give the reference to the operators if it repeats. |
<!-- generated:messages end -->

`<step>` is the review step, `<provider>` the adapter, `<reference>` the review's reference, which finds the full
error in the log. Messages never contain secrets, prompts, code or stack traces.

### Installation problems

| Symptom | Cause and fix |
|---|---|
| `serve` exits at once with `sandbox: runs as root (uid 0)` / `runs with group root (gid 0)` | Run as 10001:10001 (`runAsUser`/`runAsGroup`, `user:`, `--user`) |
| `sandbox: has Linux capabilities` | Drop all (`capabilities.drop: [ALL]`, `cap_drop: [ALL]`, `--cap-drop ALL`); never privileged, never `cap_add` |
| `sandbox: may gain privileges` | `allowPrivilegeEscalation: false` / `no-new-privileges` |
| `sandbox: runs without seccomp` | `seccompProfile: RuntimeDefault`; never `seccomp=unconfined` |
| `sandbox: its root filesystem is writable` | `readOnlyRootFilesystem: true` / `read_only: true` / `--read-only`, with `/tmp`, `/work` and `/data` mounted |
| `secrets (<provider>): <name> …` at start | The secret is missing, unreadable, or also set in the environment; run `ai-review secrets check` in the container |
| `/readyz` answers 503 | The service is still starting (secrets, database) or draining; its log says which |
| CI jobs get 401 from the service | The ID token's issuer is GitLab's external URL: when the service reaches GitLab at another address, set `AI_REVIEW_OIDC_ISSUER` to the external URL |
| `/ai-review` comments do nothing | The project has no webhook (`ai-review admin webhooks sync`), or GitLab refuses to call a private address: an administrator allows *requests to the local network from webhooks and integrations* |
| The job says the service is unreachable | `AI_REVIEW_SERVICE_URL` is wrong, or the runner cannot reach the ingress |
| `ai-review config validate` lists problems | Each line names the file, the line and the setting; values that look like secrets are refused — name an environment variable in a `*_env` setting instead |

## Command reference

The image's `ai-review` command:

<!-- generated:commands start -->
```text
usage: ai-review [-h] [--version] COMMAND ...

AI code review for GitLab merge requests.

positional arguments:
  COMMAND
    config    Check and show configuration.
    run       Gate check (or on-demand review) of an MR, inside its CI job (Tier 1).
    submit    Ask the AI review service for a gate check or an on-demand review (Tier 2).
    admin     Administer the AI review service (Tier 2).
    serve     Run the Review Service (Tier 2).
    secrets   Check the service's secrets (Tier 2).
    docs      Regenerate the README's reference parts (developers).

options:
  -h, --help  show this help message and exit
  --version   Print the version.
```

#### `ai-review config`

```text
usage: ai-review config [-h] SUBCOMMAND ...

Check and show configuration.

positional arguments:
  SUBCOMMAND
    validate  Check a defaults.yaml or ai-review-rules.yaml file.
    show      Print the effective settings of a review.

options:
  -h, --help  show this help message and exit

Exit codes: 0 valid, 1 invalid configuration, 2 an environment, GitLab or usage problem.
```

#### `ai-review config validate`

```text
usage: ai-review config validate [-h] [--kind {defaults,project}] file

Check a defaults.yaml or ai-review-rules.yaml file without contacting any service.

positional arguments:
  file                  The file to check.

options:
  -h, --help            show this help message and exit
  --kind {defaults,project}
                        What the file is; default: 'project' when its name is the project file name
                        (AI_REVIEW_PROJECT_FILE, default ai-review-rules.yaml), else 'defaults'.
```

#### `ai-review config show`

```text
usage: ai-review config show [-h] [--defaults DEFAULTS] [--project-file PROJECT_FILE |
                             --project PROJECT] [--mr MR] [--label LABEL] [--full]

Print the effective settings: defaults, then the project file, then MR overrides. Settings name
environment variables, never their values.

options:
  -h, --help            show this help message and exit
  --defaults DEFAULTS   defaults.yaml to use; default: AI_REVIEW_DEFAULTS_FILE, else the built-in
                        defaults.
  --project-file PROJECT_FILE
                        The project's ai-review-rules.yaml; default: none.
  --project PROJECT     Project id or path (group/name) in GitLab; with --mr, read the MR's settings
                        from GitLab.
  --mr MR               Merge request iid; requires --project.
  --label LABEL         An MR label, e.g. ai-review::skip; may be repeated.
  --full                As if /ai-review full was asked for.
```

#### `ai-review run`

```text
usage: ai-review run [-h] [--project PROJECT] [--mr MR] [--sha SHA] [--on-demand] [--dry-run]
                     [--job-timeout JOB_TIMEOUT] [--secret-report SECRET_REPORT] [--report REPORT]
                     [--reports-json REPORTS_JSON]

Review the MR in this CI job and gate the pipeline. Defaults come from GitLab's CI variables.

options:
  -h, --help            show this help message and exit
  --project PROJECT     Target project id or path; default: CI_MERGE_REQUEST_PROJECT_ID.
  --mr MR               Merge request iid; default: CI_MERGE_REQUEST_IID.
  --sha SHA             The pipeline's commit; default: CI_COMMIT_SHA, else the MR's head.
  --on-demand           Review without gating: never blocks, keeps the gate.
  --dry-run             Print the review instead of posting it.
  --job-timeout JOB_TIMEOUT
                        The job's time limit in seconds; default: CI_JOB_TIMEOUT. The job stops
                        itself 2 minutes earlier.
  --secret-report SECRET_REPORT
                        GitLab Secret Detection report; default: gl-secret-detection-report.json if
                        present.
  --report REPORT       A further analyser report (SAST, dependency scanning, Code Quality); may be
                        repeated.
  --reports-json REPORTS_JSON
                        Further reports as a JSON list of paths (the component's analyser_artifacts
                        input); missing files are skipped.

Exit codes: 0 pass, 1 block, 2 system error (the CI component lets the job fail with 2: the pipeline
passes with a warning).
```

#### `ai-review submit`

```text
usage: ai-review submit [-h] [--project PROJECT] [--mr MR] [--sha SHA] [--on-demand] [--full]
                        [--wait] [--job-timeout JOB_TIMEOUT]

Tier 2 CI client. Defaults come from GitLab's CI variables; the ID token from AI_REVIEW_ID_TOKEN,
the service from AI_REVIEW_SERVICE_URL.

options:
  -h, --help            show this help message and exit
  --project PROJECT     Target project id; default: CI_MERGE_REQUEST_PROJECT_ID.
  --mr MR               Merge request iid; default: CI_MERGE_REQUEST_IID.
  --sha SHA             The pipeline's commit; default: CI_COMMIT_SHA.
  --on-demand           An on-demand review: never blocks.
  --full                With --on-demand: review the whole MR.
  --wait                Wait for the outcome (the CI jobs always do).
  --job-timeout JOB_TIMEOUT
                        The job's time limit in seconds; default: CI_JOB_TIMEOUT.

Exit codes: 0 pass, 1 block, 2 system error, e.g. the service is unreachable (the pipeline passes
with a warning).
```

#### `ai-review admin`

```text
usage: ai-review admin [-h] AREA ...

Operator commands, with your own GitLab token (GITLAB_TOKEN) and AI_REVIEW_SERVICE_URL.

positional arguments:
  AREA
    configuration  Read or replace the service's defaults.yaml.
    webhooks       Comment webhooks of the projects.
    report         The success metrics of a period, as JSON.

options:
  -h, --help       show this help message and exit

Exit codes: 0 done, 1 refused (an invalid file, a rejected revision), 2 a usage, environment or
network problem.
```

#### `ai-review admin configuration`

```text
usage: ai-review admin configuration [-h] ACTION ...

The service's defaults.yaml, kept as numbered revisions; a change restarts the service with it, or
is refused and the previous revision stays.

positional arguments:
  ACTION
    get        Print the active defaults.yaml.
    set        Replace defaults.yaml.
    revisions  List the revisions, newest first.
    revision   Show one revision.

options:
  -h, --help   show this help message and exit
```

#### `ai-review admin configuration get`

```text
usage: ai-review admin configuration get [-h] [--output OUTPUT]

Its first line names its revision.

options:
  -h, --help       show this help message and exit
  --output OUTPUT  Write it to this file instead of standard output.
```

#### `ai-review admin configuration set`

```text
usage: ai-review admin configuration set [-h] [--wait] [--if-match IF_MATCH] file

Checked, then applied by a restart.

positional arguments:
  file                 The new defaults.yaml (as `get` wrote it).

options:
  -h, --help           show this help message and exit
  --wait               Wait until the service runs with it, or refused it.
  --if-match IF_MATCH  The revision it is based on; default: the file's first line.
```

#### `ai-review admin configuration revisions`

```text
usage: ai-review admin configuration revisions [-h]

Each revision's number, status, author and time.

options:
  -h, --help  show this help message and exit
```

#### `ai-review admin configuration revision`

```text
usage: ai-review admin configuration revision [-h] number

One revision's status and, if refused, why.

positional arguments:
  number      The revision number.

options:
  -h, --help  show this help message and exit
```

#### `ai-review admin webhooks`

```text
usage: ai-review admin webhooks [-h] ACTION ...

GitLab sends /ai-review comments to the service through one webhook per project.

positional arguments:
  ACTION
    sync      Create the missing comment webhooks of the enabled projects.

options:
  -h, --help  show this help message and exit
```

#### `ai-review admin webhooks sync`

```text
usage: ai-review admin webhooks sync [-h] [--group GROUP] [--dry-run]

Needs GITLAB_URL and GITLAB_WEBHOOK_SECRET too; your token needs api and Maintainer.

options:
  -h, --help     show this help message and exit
  --group GROUP  Only projects in this group (and its subgroups).
  --dry-run      Only list what would be done.
```

#### `ai-review admin report`

```text
usage: ai-review admin report [-h] --from FIRST --to LAST [--project PROJECT]

Reviews, gate checks, findings and tokens; both days included (UTC).

options:
  -h, --help         show this help message and exit
  --from FIRST       First day, YYYY-MM-DD.
  --to LAST          Last day, YYYY-MM-DD.
  --project PROJECT  Only this project (its numeric id).
```

#### `ai-review serve`

```text
usage: ai-review serve [-h]

Run the Review Service: REST API, supervisor and review processes. It refuses to start outside the
hardened container (sandbox: … lines).

options:
  -h, --help  show this help message and exit

Exit codes: 0 stopped (after finishing the running steps), 2 refused to start: sandbox,
configuration or secrets problem.
```

#### `ai-review secrets`

```text
usage: ai-review secrets [-h] SUBCOMMAND ...

Load the service's secrets with the provider defaults.yaml names (secrets.provider), as ai-review
serve does at start, and print each name with ok or its problem — never a value. Run it in the
service's container.

positional arguments:
  SUBCOMMAND
    check     Load every secret the service needs and report each name.

options:
  -h, --help  show this help message and exit

Exit codes: 0 every required secret is there, 2 a secret or the store has a problem.
```

#### `ai-review secrets check`

```text
usage: ai-review secrets check [-h]

Exit 0 when every required secret is there, 2 otherwise.

options:
  -h, --help  show this help message and exit
```

#### `ai-review docs`

```text
usage: ai-review docs [-h] SUBCOMMAND ...

Documentation generated from the code. Run it in a checkout of the repository.

positional arguments:
  SUBCOMMAND
    readme    Regenerate README.md and openapi.json.

options:
  -h, --help  show this help message and exit

Exit codes: 0 up to date (or written), 1 out of date (--check), 2 a problem, e.g. a setting without
a description.
```

#### `ai-review docs readme`

```text
usage: ai-review docs readme [-h] [--check] [--root ROOT]

Replace every generated region of README.md and write openapi.json; text outside the region markers
is never changed. Reads only the repository: no network, no environment values.

options:
  -h, --help   show this help message and exit
  --check      Only compare: exit 1 and name the files that are out of date.
  --root ROOT  The repository checkout; default: the current directory.
```
<!-- generated:commands end -->

## API reference

The Tier 2 service's REST API, under `/v1`. The full OpenAPI document is [`openapi.json`](openapi.json); a
running service serves it at `/v1/openapi.json`. `/healthz` answers while the process runs, `/readyz` once it can
work. Errors are problem details (`application/problem+json`).

<!-- generated:api start -->
| Method | Path | What it does | Authentication |
|---|---|---|---|
| POST | `/v1/projects/{project_id}/merge-requests/{mr_iid}/gate-checks` | Gate check for a pipeline: pass, block, or review first. | A CI job's ID token (`Authorization: Bearer`, audience ai-review). |
| GET | `/v1/gate-checks/{check_id}` | Outcome of a gate check; `?wait=` long-polls (max 60 s). | A CI job's ID token for that MR, or an administrator's GitLab token. |
| GET | `/v1/projects/{project_id}/merge-requests/{mr_iid}/gate` | The MR's current gate state. | A CI job's ID token for that MR, or an administrator's GitLab token. |
| POST | `/v1/reviews` | On-demand review: never blocks, never changes the gate. | A CI job's ID token for that MR, or an administrator's GitLab token. |
| GET | `/v1/reviews` | List reviews, newest first. | An administrator's own GitLab token (`Authorization: Bearer`); the user must be in AI_REVIEW_ADMINS. |
| GET | `/v1/reviews/{review_id}` | Status and result of a review; `?wait=` long-polls (max 60 s). | A CI job's ID token for that MR, or an administrator's GitLab token. |
| POST | `/v1/reviews/{review_id}/attempts` | Retry: a new attempt resumes at the first unfinished step. | An administrator's own GitLab token (`Authorization: Bearer`); the user must be in AI_REVIEW_ADMINS. |
| POST | `/v1/gitlab-events` | Receive GitLab webhooks (Note Hook: `/ai-review` comments). | GitLab's `X-Gitlab-Token` header: the webhook secret, GITLAB_WEBHOOK_SECRET. |
| GET | `/v1/configuration` | The active defaults.yaml, with its ETag. | An administrator's own GitLab token (`Authorization: Bearer`); the user must be in AI_REVIEW_ADMINS. |
| PUT | `/v1/configuration` | Replace defaults.yaml; the service restarts with it. | An administrator's own GitLab token (`Authorization: Bearer`); the user must be in AI_REVIEW_ADMINS. |
| GET | `/v1/configuration/revisions` | Every revision, the newest first. | An administrator's own GitLab token (`Authorization: Bearer`); the user must be in AI_REVIEW_ADMINS. |
| GET | `/v1/configuration/revisions/{number}` | One revision; `?wait=` until it is active or rejected. | An administrator's own GitLab token (`Authorization: Bearer`); the user must be in AI_REVIEW_ADMINS. |
| GET | `/v1/report` | Reviews, gate checks, findings and tokens of a period. | An administrator's own GitLab token (`Authorization: Bearer`); the user must be in AI_REVIEW_ADMINS. |
<!-- generated:api end -->

## Licensing

The reviewer is an automated, shared user of an AI model that reads your proprietary code. Use **company
accounts only**: a company API account (Anthropic, OpenAI, Gemini **paid tier**), a cloud platform (AWS Bedrock,
Azure OpenAI, Google Vertex AI) or your own model server. Personal chat subscriptions (Claude Pro/Max, ChatGPT
Plus/Pro, Google AI Pro/Ultra) forbid such use, and a person's business seat belongs to one named person. The
Gemini API's free tier may use what it is sent to improve Google's products and is not usable for code. Check
your provider's current terms before you start — on data retention and training, data residency (pick the
region before creating projects), and spend limits (one key per environment, each with a limit).
