# AI Code Review for GitLab: installation and configuration

This document is part of the [AI Code Review for GitLab](README.md) documentation.

**Contents**

- [Installation](#installation)
  - [Prerequisites](#prerequisites)
  - [Build the reviewer image](#build-the-reviewer-image)
  - [Install Tier 1](#install-tier-1)
  - [Install Tier 2](#install-tier-2)
  - [Install Tier 3](#install-tier-3)
  - [Move between Tier 2 and Tier 3](#move-between-tier-2-and-tier-3)
  - [Migrate from Tier 1 to Tier 2](#migrate-from-tier-1-to-tier-2)
  - [Upgrade, reconfigure, and uninstall](#upgrade-reconfigure-and-uninstall)
- [Configuration](#configuration)
  - [Tier 1: CI/CD variables](#tier-1-cicd-variables)
  - [Tier 2: Review Service configuration](#tier-2-review-service-configuration)
  - [Tier 3: Review Service configuration](#tier-3-review-service-configuration)
  - [Project settings: `ai-review-rules.yaml`](#project-settings-ai-review-rulesyaml)
- [Building and deploying from the source with make](#building-and-deploying-from-the-source-with-make)
  - [Repository layout](#repository-layout)
  - [Build and push the image with make](#build-and-push-the-image-with-make)
  - [make targets](#make-targets)
  - [The source repository's own pipeline](#the-source-repositorys-own-pipeline)

## Installation

The reviewer is distributed as **source code only**: there is no prebuilt image to download. You build the reviewer image on your own infrastructure and push it to your own registry; every CI job and (in Tier 2) the Review Service runs that image. Every installation follows three steps:

1. Check the [Prerequisites](#prerequisites).
2. [Build the reviewer image](#build-the-reviewer-image) and push it to your registry.
3. Install your chosen tier: [Install Tier 1](#install-tier-1) (GitLab and a dedicated runner only), [Tier 2](#install-tier-2) (adds the Review Service) or Tier 3 (the Review Service publishes the reviews of your developers' own coding agents). Each guide includes full GitLab preparation instructions.

### Prerequisites

**Required for every tier:**

- **GitLab 19.4 or later**, (Free or any paid tier). The reviewer fetches pipeline analyzer reports through an API added in GitLab 19.4.

**Required for Tiers 1 and 2:**

- **An account with one model provider**, used through a company contract (see [Licensing](README.md#licensing)).
- **GitLab runners** capable of running Docker containers (Docker or Kubernetes executor) for the `ai-review` job. Privileged mode is not needed.
- **A build machine**, with Docker (on Windows, Docker inside a WSL distribution) and a container registry reachable by your runners (and in Tier 2 by the service's platform).
- **Outbound network access** from the runners (Tier 1) or the Review Service (Tier 2) to GitLab and the model provider's endpoint (see [Network](#network)).

**Additional prerequisites for Tier 2:**

Choose one supported hosting platform for the Review Service:

|Platform	|Requirements |
|---	|--- |
|**Single Linux host (Docker Compose)** |Docker Engine + Compose plugin, ~4 CPUs, 7 GiB RAM, 10 GiB disk ([Sizing](#sizing); an EC2 instance also works|
|**Kubernetes (Helm)** |Helm 3 or 4, an ingress controller, and a block-storage StorageClass (`ReadWriteOnce`, **not** NFS)|
|**Amazon EKS** |AWS Load Balancer Controller and EBS CSI driver. **ECS and Fargate are not supported** because their persistent storage is a network file system and the service's database requires block storage|

Tier 2 also requires:

- **A Linux administration host** to run the setup script, with Docker installed and one-time `sudo` access to create `/opt/ai-review`. For Docker Compose, this is the service machine itself; for Kubernetes, a machine where `kubectl` and `helm` reach the cluster; for EKS, also the aws CLI with access to the account.
- **A hostname with a TLS certificate** for the Review Service, for example `ai-review.example.com`.
- **Network reachability:** HTTPS from GitLab runners to the service (CI jobs), HTTPS from GitLab to the service (comment webhooks), and outbound HTTPS from the service to GitLab and the model endpoint.

**Additional prerequisites for Tier 3:**

- **One supported hosting platform** for the Review Service: a single Linux host with Docker Engine and the Compose plugin, Kubernetes with Helm 3 or 4, or Amazon EKS. Tier 3 needs no runner and no model provider account for the installation.
- **A Linux administration host** to run the setup script, with Docker installed and one-time `sudo` access to create `/opt/ai-review`.
- **A hostname with a TLS certificate** for the Review Service, for example `ai-review.example.com`.
- **A group Owner's token** (scope `api`) for the GitLab group that owns the OAuth application your developers sign in with—usually the top-level group of your projects. The setup script creates the application in that group; the token is never stored.
- **Coding agents** for your developers that Tier 3 supports (the setup script's `--agent-pack list` names them), used under your company's rules for AI tools.
- **Network reachability:** HTTPS from the developers' machines to the Review Service and to GitLab, and outbound HTTPS from the service to GitLab. GitLab never calls the service.

#### Sizing

Estimates assume MRs of up to roughly 120 files and repositories up to roughly 400 MB. Because a review spends most of its time waiting on model API calls, CPU usage stays low.

Tier 1, one review job:

| Resource | Estimate | Request | Limit |
|---|---|---|---|
| Memory | about 450 MB | 700 MiB | 1 GiB |
| CPU | about 0.15 CPU, 1 at peaks | 0.25 CPU | 2 CPU |
| Disk | about 500 MB | 1 GiB | 1 GiB |

Tier 2, Review Service container running 5 concurrent reviews and 2 concurrent questions:

| Resource | Estimate | Request | Limit |
|---|---|---|---|
| Memory | about 3.2 GB | 5 GiB | 6.5 GiB |
| CPU | about 1 CPU, 2 at peaks | 1.5 CPU | 4 CPU |
| `/work` | about 2.7 GB | 6 GiB | 8 GiB |
| `/data` | about 1 GB | 2 GiB | — |
| `/tmp` | small | 64 MiB in memory | — |

Tier 2 Service Needs 5–6.5 GiB RAM for 5 Concurrent Reviews vs. 0.7–1 GiB per Tier 1 Job

![Sizing](./static/sizing.png)

Tier 3 reviews nothing in the service: the setup scripts give it 1 GiB of memory and 1 CPU at most (Kubernetes: requests of 256 MiB and 0.2 CPU), and `/data` grows by the MRs' version numbers only.

In Tier 2, each additional concurrent review adds roughly **0.7 GiB** of memory and **1.2 GiB** in `/work`. For repositories substantially larger than 400 MB, increase both the workspace cap (`AI_REVIEW_MAX_WORKSPACE_MB` / `review_process.max_workspace_mb`) and `/work`. Retaining review records longer than 90 days adds approximately **100 MB per month** to `/data` at 10 reviews per day.

#### Network

AI Code Review calls only GitLab and your configured model provider (plus your secret store in Tier 2). Use the hostnames below when configuring firewalls or egress proxies:

| Adapter | Model endpoint | Sign-in hosts, without an API key |
|---|---|---|
| `anthropic` | `api.anthropic.com` | — |
| `openai` | `api.openai.com`, or `eu.api.openai.com` for EU data residency | — |
| `gemini` | `generativelanguage.googleapis.com` | — |
| `bedrock` | `bedrock-runtime.<region>.amazonaws.com` | `sts.<region>.amazonaws.com` |
| `azure_openai` | `<resource>.openai.azure.com` or `<resource>.services.ai.azure.com` | `login.microsoftonline.com` |
| `vertex` | `<location>-aiplatform.googleapis.com`, or `aiplatform.googleapis.com` for `global` | `oauth2.googleapis.com`, `sts.googleapis.com`, `iamcredentials.googleapis.com` |
| `openai_compatible` | your server's host | — |

A Tier 2 service with a secret store also calls the store: Vault's host, or
`secretsmanager.<region>.amazonaws.com`.

| From | To | Why | Tier |
|---|---|---|---|
| Runners | GitLab, model endpoint | Review job reads the MR and calls the model | 1 |
| Runners | Review Service (HTTPS) | AI review job requests a review and checks status | 2 |
| GitLab | Review Service (HTTPS) | Comment webhooks | 2 |
| The service | GitLab, the model endpoint, secret store | Reviews, answers, secret retrieval | 2 |
| Developers' machines | Review Service (HTTPS), GitLab (HTTPS) | The agent asks for the brief and submits the review; sign-in with GitLab in the browser | 3 |
| The service | GitLab, secret store | MRs, discussions, a developer's role, posting the review | 3 |

### Build the reviewer image

This is the first step of every installation. Authenticate to your registry (`docker login <your registry's host>`), then run from the root of the source repository:

```sh
docker build --pull --target runtime -t <reviewer image>:<image tag> .
docker push <reviewer image>:<image tag>
```

- `<reviewer image>`: the image's name in your registry, for example `registry.example.com/platform/ai-review`.
- `<image tag>`: Reviewer version tag, for example `1.1.0`.
- `--pull` fetches a fresh base image so the latest security fixes are included; `--target runtime` builds the minimal runtime image without build tools.

Log in to the registry first (`docker login <your registry's host>`). Scan the image before you use it, for
example with Trivy (`trivy image <reviewer image>:<image tag>`).

Scan the built image before deploying—for example with Trivy (`trivy image <reviewer image>:<image tag>`). You can also run `make image image-scan image-push` after setting `.env.local`, which builds, fails on any fixable `HIGH` or `CRITICAL` vulnerability, and pushes the image (see
[Building and deploying from the source with make](#building-and-deploying-from-the-source-with-make)).

The remainder of this document refers to the pushed image as `<reviewer image>:<image tag>`.

**The setup scripts pin the image.** In Tiers 2 and 3 you give the setup script `<reviewer image>:<image tag>`. The script pulls it from your registry and runs it pinned by its SHA-256 digest, so the exact build you scanned runs, and an image tag pushed again changes nothing until the next `--upgrade`. With Docker Compose, an image built on the same host and never pushed runs by its image tag.

### Install Tier 1

#### Tier 1, Step 1: Check prerequisites

Verify the shared [Prerequisites](#prerequisites) and confirm `<reviewer image>:<image tag>` has been built and pushed
([Build the reviewer image](#build-the-reviewer-image)).

#### Tier 1, Step 2: Create the bot user and access token

1. Create a dedicated GitLab user for the reviewer, for example `ai-review-bot`. Its name appears on every review comment.
2. Assign it the **Developer** role in the groups or projects to review (Developer is required to read pipeline Secret Detection reports).
3. Create a personal access token for the bot user with scope `api`. This becomes the CI/CD variable `GITLAB_API_TOKEN`, used to read MRs and repository files and to post, update, and resolve only its own comments.
4. *(Optional)* Create a second personal access token for the same user with only scope `read_repository`, stored as `GITLAB_READ_TOKEN`. When provided, cloning uses `GITLAB_READ_TOKEN` while `GITLAB_API_TOKEN` is used exclusively for GitLab API calls.

#### Tier 1, Step 3: Register a dedicated runner

Register a dedicated GitLab runner solely for the `ai-review` job with the runner tag `ai-review` (you can override this in the job's tags).

**Use a dedicated runner—never one that executes other CI jobs.** The configuration below restricts allowed images to the reviewer image and removes all container privileges. Other CI jobs will break on this runner: their images will be rejected (`not present on list of allowed images`), and commands needing root privileges such as `apt-get install` will fail (`Operation not permitted`).

Follow these steps when registering:

- In GitLab (**Settings → CI/CD → Runners → New project runner**, or the equivalent group page), set runner tag `ai-review` and leave **Run untagged jobs** switched off so regular jobs remain on your existing runners.
- Never attach the `ai-review` tag or the settings below to a runner already executing other workloads. One `gitlab-runner` installation can host multiple runners: running `gitlab-runner register` adds a separate `[[runners]]` block in `config.toml`.
- If `gitlab-runner` runs as a Linux system service (the standard setup), register with sudo `gitlab-runner register` so the runner writes into `/etc/gitlab-runner/config.toml`. Without `sudo`, registration writes to `~/.gitlab-runner/config.toml`, which the system service ignores, leaving the runner offline in GitLab. If that occurred, copy the `[[runners]]` block into `/etc/gitlab-runner/config.toml` with `sudo`, run `sudo systemctl restart gitlab-runner`, and delete `~/.gitlab-runner/config.toml` (which holds the runner token).

Add the Docker executor settings below to the new `[[runners]]` block in `config.toml`, keeping the `url`, token, and other fields written by `gitlab-runner register` (`limit` sets max simultaneous reviews):

```toml
[[runners]]
  name = "ai-review"
  executor = "docker"
  limit = 5                          # reviews at the same time
  [runners.docker]
    privileged = false
    cap_drop = ["ALL"]
    security_opt = ["no-new-privileges"]
    allowed_images = ["<reviewer image>:*"]          # the reviewer image you built
```

Each review job needs roughly 700 MiB memory, 0.25–2 CPUs, and 1 GiB disk ([Sizing](#sizing)). If the runner does not enforce every hardening control enforced by the Tier 2 service (such as a read-only root filesystem), the job prints `sandbox: warning`: lines and continues normally.

#### 4. Tier 1, Step 4: Configure CI/CD variables

Define variables in **Settings → CI/CD → Variables** of the group containing your projects so every project inherits them. Do **not** mark them **Protected**—MR pipelines usually run on unprotected branches and would not receive protected variables. Mark every secret **Masked**.

**Restrict secrets to the `ai-review` job**: Without an environment scope, CI/CD variables are exposed to every job in the pipeline (including build and test jobs). Because the `ai-review` job declares environment: `{ name: ai-review, action: access }` (which accesses the environment without creating a deployment), set **Environments** to `ai-review` on all secret variables: `GITLAB_API_TOKEN`, `GITLAB_READ_TOKEN`, `AI_REVIEW_MODEL_API_KEY`, and any cloud provider credentials.

**Always required:**

- `GITLAB_API_TOKEN`: Bot user's `api`-scoped token (Masked, Environment: `ai-review`).
- `AI_REVIEW_MODEL_ADAPTER`: Provider adapter name, for example `openai`.
- `AI_REVIEW_MODEL`: Model ID as named by the provider.

**Provider-specific variables:**

| `AI_REVIEW_MODEL_ADAPTER` | Also required | Optional |
|---|---|---|
| `anthropic` | `AI_REVIEW_MODEL_API_KEY` | `AI_REVIEW_MODEL_BASE_URL` |
| `openai` | `AI_REVIEW_MODEL_API_KEY` | `AI_REVIEW_MODEL_BASE_URL`, e.g. `https://eu.api.openai.com/v1` for EU data residency |
| `gemini` | `AI_REVIEW_MODEL_API_KEY` (paid tier) | `AI_REVIEW_MODEL_BASE_URL` |
| `bedrock` | `AI_REVIEW_MODEL_REGION` and AWS credentials | `AI_REVIEW_MODEL_BASE_URL` |
| `azure_openai` | `AI_REVIEW_MODEL_BASE_URL`, e.g. `https://myresource.openai.azure.com` | `AI_REVIEW_MODEL_API_KEY`; (if omitted, uses Microsoft Entra ID)|
| `vertex` | `AI_REVIEW_MODEL_PROJECT`, `AI_REVIEW_MODEL_REGION` and Google credentials | `AI_REVIEW_MODEL_BASE_URL` |
| `openai_compatible` | `AI_REVIEW_MODEL_BASE_URL`, e.g. `https://vllm.example.com/v1`, and `AI_REVIEW_MODEL_CONTEXT_WINDOW` | `AI_REVIEW_MODEL_API_KEY` |

For every variable, accepted values, and defaults: [Tier 1: CI/CD variables](#tier-1-cicd-variables).

#### Optional: Dry-run on one merge request without posting

To inspect what the reviewer would report on an MR before adding the CI job, run `--dry-run` locally—it reads GitLab normally and prints the review without posting any comments. Put the Step 4 variables plus `GITLAB_URL` into a private file (for example, `trial.env`, one `NAME=value` per line) and execute:

```sh
docker run --rm --user 10001:10001 --read-only --cap-drop ALL --security-opt no-new-privileges \
  --tmpfs /tmp --tmpfs /work --env-file trial.env \
  <reviewer image>:<image tag> ai-review run --project <group of your project>/<name of your project> --mr <MR number> --dry-run
```

Delete `trial.env` afterward because it contains the bot token and model key.

#### Tier 1, Step 5: Add the AI review job to your project

1. Print the CI job definition with your image populated:

```sh
docker run --rm <reviewer image>:<image tag> ai-review ci-template --image <reviewer image>:<image tag>
```

2. Paste it into your project's `.gitlab-ci.yml` alongside GitLab Secret Detection:

```yaml
include:
  - template: Jobs/Secret-Detection.gitlab-ci.yml
variables:
  AST_ENABLE_MR_PIPELINES: "true"   # Secret Detection runs in MR pipelines too

# the AI review job, as ai-review ci-template printed it
ai-review:
  image:
    name: <reviewer image>:<image tag>
    entrypoint: [""]
  stage: test
  timeout: 35m
  tags: [ai-review]
  environment: { name: ai-review, action: access }
  # … the rest as printed
```

Secret Detection is strongly recommended. Without its report the review still runs, but the summary note warns that code was sent to the model without a secret scan.

3. *(Optional)* Add `ai-review-rules.yaml` to the repository root to adjust strictness, add team rules, or disable reviews (`enabled: false`). Without the file, defaults apply.

Keys you may customize in the pasted job (leave all other printed lines unchanged):

| Key | As printed | Meaning |
|---|---|---|
| `image: name:` | `<reviewer image>:<image tag>` | Reviewer image. Change the image tag here to upgrade, or reference a group CI/CD variable ([Upgrade, reconfigure, and uninstall](#upgrade-reconfigure-and-uninstall)) |
| `stage` | `test` | Pipeline stage for the job (must exist in your pipeline) |
| `timeout` | `35m` | Time limit of the review job; the review stops 3 minutes earlier and posts what it has |
| `tags` | `[ai-review]` | Runner tags selecting dedicated AI review runners |
| `needs` | `secret_detection` | Upstream jobs the review waits for (see below) |

The job executes in every MR pipeline—on every new commit, rerun, or Retry—and fails the pipeline when the gate is blocked. If the reviewer or provider fails, the job exits with a warning (`exit 2`) and never fails the pipeline. MRs labeled `ai-review::skip` get no `ai-review` job because the job's `rules` exclude them.

By default, `ai-review` waits for `secret_detection` and ingests any SAST, Dependency Scanning, and Code Quality reports (`artifacts:reports`) that finished beforehand. To make the review wait for another analyzer job, add it to `needs`:

```yaml
  needs:
    - { job: secret_detection, artifacts: false, optional: true }
    - { job: semgrep-sast, artifacts: false }
```

#### Tier 1, Step 6: Verify the installation

Open a merge request in the project. The ai-review job runs after secret_detection, logs each step and final verdictverdict (see [What the job log shows](README.md#what-the-job-log-shows)),and posts inline threads plus an AI review summary note for any open findings. If anything goes wrong, check the job log and [Troubleshooting](README.md#troubleshooting). To inspect the effective settings resolved for an MR, run `ai-review config show --project <group of your project>/<name of your project> --mr <MR number>` with the reviewer  image
(see [Command reference](REFERENCE.md#command-reference)).

### Install Tier 2

Tier 2 adds the centralized **Review Service**. After preparing GitLab and a dedicated runner, **one setup script** automates the rest: generating `defaults.yaml`, saving secrets in your platform's store, launching the service, and creating project webhooks for comment commands. Three platform scripts are included: `setup-compose.sh` (single machine with Docker Compose), `setup-k8s.sh` (Kubernetes with Helm), and `setup-aws.sh` (Amazon EKS). The same script later handles upgrades (`--upgrade`) and removal (`--uninstall`). Follow Steps 1–10 in order because each builds on the previous steps.

#### Tier 2, Step 1: Check prerequisites

Verify both shared and Tier 2 [Prerequisites](#prerequisites), build and push `<reviewer image>:<image tag>` ([Build the reviewer image](#build-the-reviewer-image)).

#### Tier 2, Step 2: Create the bot user and access tokens

1. Create a GitLab user for the reviewer, for example `ai-review-bot`.
2. Give it the **Developer** role in the groups or projects to review (needed to read Secret Detection reports).
3. Create a personal access token with scope **`api`**. (`GITLAB_API_TOKEN`). The service reads MRs and files with it and posts, updates, and resolves only its own comments.
4. *(Optional)* Create a second personal access token for the same user with only scope `read_repository` (`GITLAB_READ_TOKEN`), so Git clones never use the `api` token.

Record the tokens securely for Step 5—GitLab displays each token only once.

#### Tier 2, Step 3: Register a dedicated runner for the AI review job

In Tier 2, `ai-review` jobs still run in project pipelines, but they only call the Review Service and wait.

1. In GitLab (**Settings → CI/CD → Runners → New project runner**, or the same page of a group): set runner tag `ai-review` and leave **Run untagged jobs** switched off.
2. On the runner host, register with `sudo gitlab-runner register` (for standard Linux system-service installs) so configuration writes to `/etc/gitlab-runner/config.toml` rather than `~/.gitlab-runner/config.toml` (which leaves the runner offline).
3. Update the new `[[runners]]` section in `config.toml`, keeping `url`, `token`, and other generated lines:

   ```toml
   [[runners]]
     name = "ai-review"
     executor = "docker"
     limit = 10                         # AI review jobs at the same time; in Tier 2 they only wait
     [runners.docker]
       privileged = false
       cap_drop = ["ALL"]
       security_opt = ["no-new-privileges"]
       allowed_images = ["<reviewer image>:*"]          # the reviewer image you built
   ```

4. Restart the runner service: `sudo systemctl restart gitlab-runner`.

Always use a separate runner dedicated to `ai-review` jobs—these hardening rules refuse all other images and root-level commands.

#### Tier 2, Step 4: Extract the setup scripts

The setup scripts are packaged inside the reviewer image. On your Linux administration host, extract them into a new folder:

```sh
docker run --rm -v "$PWD:$PWD" -w "$PWD" --user "$(id -u):$(id -g)" <reviewer image>:<image tag> \
  ai-review deploy-files --output ai-review-setup
cd ai-review-setup/setup
```

The extracted folder contains `setup/` (the scripts), `compose/` (Docker Compose bundle), `and helm/ai-review/` (Helm chart). In the source repository, the same scripts live in `deploy/setup`. Run `./setup-compose.sh --help` (or `setup-k8s.sh` / `setup-aws.sh`) to list every option.

#### Tier 2, Step 5: Run the setup script

With `--install`, the setup script performs six actions

1. Creates `/opt/ai-review` (requesting `sudo` once)—the standard host directory holding the service's operator files.
2. Writes and validates `/opt/ai-review/defaults.yaml` from the image template for your chosen adapter and model. If the file already exists, it asks before overwriting (keeping it untouched when non-interactive). The scripts never delete `defaults.yaml`.
3. Stores secrets in your platform's store: `/opt/ai-review/service.env` (mode `0600`) for Docker Compose, Kubernetes Secret `ai-review-env` for Helm, or AWS Secrets Manager on EKS.
4. Starts the service, waits for readiness, and checks that every secret loads properly.
5. With `--webhook-group`, creates per-project webhooks for comment commands (Step 9). When `--service-url` or `--webhook-group` is not given, `--install` asks for it: the address is required (Kubernetes: `https://<host>`), and an empty group means no webhooks.
6. Saves non-secret flags to `/opt/ai-review/setup.env` so later `--upgrade` and `--uninstall` runs reuse them automatically.

**Secrets input:** Export secrets as environment variables rather than passing them on the command line (where other users on the host could read them); any unset required secret is prompted interactively without echoing input:

| Variable | Required | Value |
|---|---|---|
| `GITLAB_API_TOKEN` | yes | Bot user's `api`-scoped token from Step 2 |
| `AI_REVIEW_MODEL_API_KEY` | provider-dependent | Provider API key (not needed for Bedrock, Vertex AI, or Azure OpenAI with Microsoft Entra ID) |
| `GITLAB_READ_TOKEN` | no | Bot user's `read_repository`-scoped token from Step 2 |
| `GITLAB_WEBHOOK_SECRET` | no | Shared secret sent with GitLab comment webhooks (auto-generated if omitted) |
| `GITLAB_MAINTAINER_TOKEN` | with `--webhook-group` | Your own api-scoped token with Maintainer role on the projects; used only to create webhooks and **never stored** |

**Options for generating** `defaults.yaml` (used only at `--install`, or on a move to Tier 2; afterward, edit `/opt/ai-review/defaults.yaml` directly):

| Option | Required for| Value |
|---|---|---|
| `--adapter` | All installs | `anthropic`, `openai`, `gemini`, `bedrock`, `azure_openai`, `vertex` or `openai_compatible` |
| `--model` | All installs | Primary review model ID |
| `--verifier-model` | Optional | Verification model ID. Default: `--model` |
| `--region` | `bedrock`, `vertex` | AWS region (Bedrock) or Google Cloud location, e.g., `europe-west4` or `global` (Vertex AI)|
| `--endpoint-host` | `azure_openai`, `openai_compatible` | Endpoint hostname, e.g. `myresource.openai.azure.com` |
| `--context-window` | `openai_compatible` | Context window of the hosted model in tokens |

**The service's address** (asked by `--install` when not given):

| Option | Required for | Value |
|---|---|---|
| `--service-url` | Docker Compose (Kubernetes: default `https://<host>`) | The service's address as GitLab and the CI jobs reach it: `https://` and the host name from the [Prerequisites](#prerequisites), for example `https://ai-review.example.com`. Use the same value for `AI_REVIEW_SERVICE_URL` in Step 7. For local testing without HTTPS: `http://<WSL IP>:<port>` |

Pass plain service environment variables using repeatable `--env NAME=value` options—for example
`--env AI_REVIEW_MODEL_BASE_URL=https://myresource.openai.azure.com` (`azure_openai`, `openai_compatible`) or
`--env AI_REVIEW_MODEL_PROJECT=<project id>` (`vertex`). See [Environment variables](#environment-variables) for the complete list.

##### On a single host with Docker Compose

Run on the service's Linux host:

```sh
export GITLAB_API_TOKEN=<the bot's api token>          # or leave these out and type them when asked
export AI_REVIEW_MODEL_API_KEY=<the provider's key>
./setup-compose.sh --install --image <reviewer image>:<image tag> \
  --gitlab-url https://gitlab.example.com --adapter <adapter> --model <model id> \
  --service-url https://ai-review.example.com --webhook-group <group>
```

`/opt/ai-review` then holds `compose.yaml`, `.env` (image, port, and bind address read automatically by `docker compose`), `service.env` (GitLab URL and secrets), and `defaults.yaml`. The service binds to `127.0.0.1:8080` by default (override with `--listen` and `--port`). Check status and logs from inside `/opt/ai-review` with `docker compose ps` or `docker compose logs -f ai-review`.

**HTTPS with Caddy.** Because the service listens only on loopback (`127.0.0.1`), place a TLS reverse proxy in front of it. Caddy terminates HTTPS on port `443`, forwards requests to the service, and automatically obtains and renews certificates for public hostnames:

1. Choose your certificate setup (matching the service's hostname):

   | Your situation | Certificate | Line in the Caddyfile |
   |---|---|---|
   | Hostname is in public DNS pointing to this machine, with ports 80 and 443 reachable from the internet | Caddy obtains and renews automatically from Let's Encrypt or ZeroSSL | none |
   | Internal hostname, or machine is not internet-reachable | Your company's certificate (with full chain) and key | `tls /etc/caddy/cert.pem /etc/caddy/key.pem` |

2. Copy and edit the example Caddyfile:

   ```sh
   mkdir /opt/ai-review/caddy && cp /opt/ai-review/Caddyfile.example /opt/ai-review/caddy/Caddyfile
   ```

   ```text
   ai-review.example.com {                     # the service's host name
   	reverse_proxy 127.0.0.1:8080            # the service's port (--port)
   	# tls /etc/caddy/cert.pem /etc/caddy/key.pem   # only with your company's certificate
   }
   ```

   With a company certificate, copy both files into `/opt/ai-review/caddy` as `cert.pem` and `key.pem`.

3. Validate the Caddyfile and launch Caddy on the host network:

   ```sh
   docker run --rm -v /opt/ai-review/caddy:/etc/caddy caddy:2 caddy validate --config /etc/caddy/Caddyfile
   docker run -d --name caddy --restart unless-stopped --network host \
     -v /opt/ai-review/caddy:/etc/caddy -v caddy-data:/data -v caddy-config:/config caddy:2
   ```

   Keep the `caddy-data` volume—it stores certificates and keys. Reload after edits with `docker exec -w /etc/caddy caddy caddy reload`.

4. Configure the firewall: open inbound port `443` from your runners and GitLab (plus port `80` from the internet if using automatic public certificates), and allow outbound traffic only to DNS, GitLab, and the model endpoint.

**Local single-machine testing without HTTPS (for example, GitLab in WSL)**: Bind to the machine's IP and use plain HTTP—**never do this in production** because requests transmit tokens unencrypted.

```sh
./setup-compose.sh --install ... --listen 172.20.223.204 --port 8090 \
  --gitlab-url http://172.20.223.204 --service-url http://172.20.223.204:8090 \
  --env AI_REVIEW_OIDC_ISSUER=http://localhost
```

`ip -4 addr show eth0` prints the WSL IP address. Set `AI_REVIEW_OIDC_ISSUER` to GitLab's external_url whenever the service reaches GitLab at a different address (`curl <GITLAB_URL>/.well-known/openid-configuration` prints it as `issuer`). GitLab calls local-network webhook URLs only when an administrator allows it under **Admin → Settings → Network → Outbound requests**.

##### On Kubernetes with Helm

Run from a machine where `kubectl` and `helm` reach the cluster:

```sh
export GITLAB_API_TOKEN=<the bot's api token>
export AI_REVIEW_MODEL_API_KEY=<the provider's key>
./setup-k8s.sh --install --image <reviewer image>:<image tag> \
  --gitlab-url https://gitlab.example.com --adapter <adapter> --model <model id> \
  --host ai-review.example.com --ingress-class nginx --tls-secret ai-review-tls \
  --values my-values.yaml --webhook-group <group>
```

The script creates the namespace (`--namespace`, default `ai-review`) with the restricted Pod Security level, creates Secret `ai-review-env`, writes `/opt/ai-review/values.yaml`, and deploys the Helm chart using `/opt/ai-review/defaults.yaml`. Provide the TLS Secret yourself or via cert-manager.

Because the chart's `NetworkPolicy` blocks all traffic not explicitly allowed—and works on IP CIDRs rather than hostnames—supply GitLab's and your model/proxy CIDRs in `my-values.yaml`:

```yaml
networkPolicy:
  ingressFrom:                                # the namespace of your ingress controller
    namespaceSelector: { matchLabels: { kubernetes.io/metadata.name: ingress-nginx } }
  egress:
    gitlab: { cidrs: [10.20.0.0/24] }         # GitLab's addresses
    proxy:  { cidrs: [10.40.0.5/32], ports: [3128] }   # an egress proxy to the model's public API, or:
    models: { cidrs: [10.30.0.0/16] }         # your own model server's addresses
```

See `helm/ai-review/values.yaml` for every supported chart value—including `imagePullSecrets` for private registries and `serviceAccount.annotations` for keyless cloud identities (Vertex AI, Azure OpenAI with Entra ID).

##### On AWS (Amazon EKS)

On an existing EKS cluster, `setup-aws.sh` extends `setup-k8s.sh` with AWS integrations: secrets are stored in AWS Secrets Manager and fetched using the pod's IAM role (IRSA), `defaults.yaml` sets `secrets.provider`: aws, the default ingress class is alb, and the default storage class is gp3:

```sh
export GITLAB_API_TOKEN=<the bot's api token>
./setup-aws.sh --install --image <reviewer image>:<image tag> \
  --gitlab-url https://gitlab.example.com --adapter bedrock --model <model id> --region eu-central-1 \
  --host ai-review.example.com --aws-region eu-central-1 --role-arn <role ARN> \
  --values my-values.yaml --webhook-group <group>
```

Before running `setup-aws.sh`, confirm four AWS prerequisites:

- **The pod's IAM role**  (`--role-arn`): Trusted by service account `ai-review` in namespace `ai-review` (IRSA), allowing secretsmanager:GetSecretValue on the secret (`--secret-id`, default `ai-review/production`, plus `kms:Decrypt` if using a custom KMS key), and for keyless Bedrock allowing `bedrock:InvokeModel` and `bedrock:InvokeModelWithResponseStream` on your models.
- **The network policy** Requires the VPC CNI network policy feature or Calico. In `my-values.yaml`, populate `networkPolicy.egress` with GitLab's CIDRs plus VPC interface endpoints for Bedrock (`bedrock-runtime`) and Secrets Manager (`secretStore`).
- **ALB ingress TLS** Attach your ACM certificate via ingress.annotations in `my-values.yaml`.
- **Node metadata hardening** Enforce IMDSv2 with hop limit 1 on worker nodes so pods cannot use the node's role.

On EC2 without Kubernetes, use `setup-compose.sh` directly on the instance; keyless Bedrock uses the instance role when the instance's IMDSv2 hop limit is set to 2 (the container adds one network hop).

#### Tier 2, Step 6: Verify the service

```sh
./setup-compose.sh --verify          # or setup-k8s.sh / setup-aws.sh; make service-verify
```

The script checks the service at `--service-url`, through your proxy, and prints `https://<the service's host name>/readyz: ready`. If it reports the service as not ready, inspect the logs (`cd /opt/ai-review && docker compose logs ai-review` or `kubectl -n ai-review logs deploy/ai-review`) and see [Installation and service issues](README.md#installation-and-service-issues).

#### Tier 2, Step 7: Point CI jobs to the Review Service

In **Settings → CI/CD → Variables** of the group that contains your projects, add:

| Variable | Value | Masked | Protected |
|---|---|---|---|
| `AI_REVIEW_SERVICE_URL` | `https://<the service's host name>` | no | no |

This is the only CI/CD variable Tier 2 requires. CI jobs authenticate to the Review Service using short-lived GitLab ID tokens and hold no tokens or keys.

#### Tier 2, Step 8: Add the AI review job and enable projects

1. Print the CI job definition with your image populated:

   ```sh
   docker run --rm <reviewer image>:<image tag> ai-review ci-template --image <reviewer image>:<image tag>
   ```

2. Paste it into each project's `.gitlab-ci.yml` alongside GitLab Secret Detection:

   ```yaml
   include:
     - template: Jobs/Secret-Detection.gitlab-ci.yml
   variables:
     AST_ENABLE_MR_PIPELINES: "true"   # Secret Detection runs in MR pipelines too

   # the AI review job, as ai-review ci-template printed it
   ai-review:
     image:
       name: <reviewer image>:<image tag>
       entrypoint: [""]
     stage: test
     timeout: 35m
     tags: [ai-review]
     environment: { name: ai-review, action: access }
     # … the rest as printed
   ```

   Secret Detection is strongly recommended; without its report the review still runs, but the summary note warns that code was sent to the model unscanned.

   Customizable keys in the pasted job (leave all other lines unchanged):

   | Key | As printed | Meaning |
   |---|---|---|
   | `image: name:` | `<reviewer image>:<image tag>` | Reviewer image; update here or reference a group CI/CD variable ([Upgrade, reconfigure, and uninstall](#upgrade-reconfigure-and-uninstall)) |
   | `stage` | `test` | Pipeline stage (must exist in your pipeline)|
   | `timeout` | `35m` | Time limit of the CI job. If the review is still running when it ends, the service finishes in the background and posts its threads; clicking **Retry** evaluates the commit again afterward |
   | `tags` | `[ai-review]` | Runner tags for dedicated AI review runners |
   | `needs` | `secret_detection` | Upstream jobs to wait for; add SAST, Dependency Scanning, or Code Quality jobs if you want the review to wait for their reports |

   The job runs in every MR pipeline (new commits, reruns, and Retries), fails when the gate is blocked, ends with a warning on reviewer/service errors, and is omitted whenever the MR carries label `ai-review::skip`.

3. Enable the project: Commit `ai-review-rules.yaml` with the required flag `enabled: true` to the root of the project's default branch (unless you set `projects.enabled_by_default: true` in `defaults.yaml`):



   ```yaml
   version: 1
   enabled: true
   ```

   Without it, jobs pass with `AI review is not enabled for this project`. You can add strictness overrides, ignored files, and team rules in the same file.

#### Tier 2, Step 9: Configure comment commands (webhooks)

The Review Service receives `/ai-review` comments through per-project webhooks (GitLab Free does not provide group comment webhooks). Passing `--webhook-group <group>` with your `GITLAB_MAINTAINER_TOKEN` creates webhooks in every active project of the group and its subgroups. Subsequent `--upgrade` runs create webhooks for newly added projects and synchronize the current webhook secret across all webhooks; `--uninstall` deletes them. Projects without a webhook still get pipeline reviews, but comment commands do nothing.

If the Review Service uses a private address, a GitLab administrator must permit local-network webhooks under **Admin → Settings → Network →
Outbound requests → Allow requests to the local network from webhooks and integrations**.

#### Tier 2, Step 10: Verify end-to-end operation

- [ ] `--verify` ends with `done: the service answers as it should`.
- [ ] The install printed `secrets (…): … ok` for every secret and ended with `done: Tier 2 installed; the service runs`.
- [ ] An MR in an enabled project runs the `ai-review` job; its log ends with the verdict, and the MR gets threads and the **AI review** comment if anything is open.
- [ ] The comment `/ai-review` on that MR reviews it again.

### Install Tier 3

Tier 3 keeps the centralized **Review Service**, but the review itself runs in each developer's own coding agent (Claude Code, OpenAI Codex, GitHub Copilot, Cursor, Gemini CLI and others). The service calls no model and reads no code: it gives the agent what GitLab knows about the MR, checks the agent's result, and posts it as the bot user's threads and summary note. There is no CI job, no runner, and no comment webhook. The same **setup scripts** as in Tier 2 install it with `--tier 3`: they write `defaults.yaml`, store the secrets, launch the service, print what the GitLab OAuth application needs, check the service, and write the agent packs into your projects. Follow Steps 1–8 in order because each builds on the previous steps.

#### Tier 3, Step 1: Check prerequisites

Verify the shared and Tier 3 prerequisites, and build, scan, and push `<reviewer image>:<image tag>`. Tier 3 needs no model provider account for the installation: each developer's agent uses the model its own app is set up with, under your company's rules for AI tools.

#### Tier 3, Step 2: Create the bot user and access token

1. Create a GitLab user for the reviewer, for example `ai-review-bot`.
2. Give it the **Developer** role in the groups or projects to review.
3. Create a personal access token with scope **`api`** (`GITLAB_API_TOKEN`). The service reads MRs and their discussions with it, checks each developer's role, and posts, updates, and resolves only its own comments. It reads no file, diff, or commit of your projects—the agent reads the code in its own checkout.

Record the token securely for Step 4—GitLab displays it only once. Tier 3 needs no `GITLAB_READ_TOKEN`.

#### Tier 3, Step 3: Extract the setup scripts

The setup scripts are packaged inside the reviewer image. On your Linux administration host (for Docker Compose, the service's host), extract them into a new folder:

```sh
docker run --rm -v "$PWD:$PWD" -w "$PWD" --user "$(id -u):$(id -g)" <reviewer image>:<image tag> \
  ai-review deploy-files --output ai-review-setup
cd ai-review-setup/setup
```

The extracted folder contains `setup/` (the scripts `setup-compose.sh`, `setup-k8s.sh`, and `setup-aws.sh`), `compose/` (Docker Compose bundle), and `helm/ai-review/` (Helm chart). Run every command of the following steps in `ai-review-setup/setup`. `./setup-compose.sh --help` (or `setup-k8s.sh` / `setup-aws.sh`) lists every option.

From the source repository, `make service-install`, `make service-verify`, and `make agent-pack` run the same script actions, with `SETUP`, `TIER=3`, and `SETUP_ARGS` in `.env.local`.

#### Tier 3, Step 4: Run the setup script

With `--install --tier 3`, the setup script performs seven actions:

1. Creates `/opt/ai-review` (requesting `sudo` once)—the standard host directory holding the service's operator files.
2. Creates the GitLab OAuth application your developers sign in with, in the group you name with `--oauth-group`, for the coding agents you name with `--agents`. It prints one line, for example `configured the GitLab OAuth application "AI Review (ai-review.example.com)" in the group my-group, for Claude Code, Cursor`. The application asks only for the scope `read_user` (who the developer is) and has no secret that the service uses.
3. Writes and validates `/opt/ai-review/defaults.yaml` from the image's Tier 3 template: it holds `local_reviews` with the application's ID and has no `model` section. If the file already exists, it asks before overwriting (keeping it untouched when non-interactive).
4. Stores secrets in your platform's store: `/opt/ai-review/service.env` (mode `0600`) for Docker Compose, Kubernetes Secret `ai-review-env` for Helm, or AWS Secrets Manager on EKS.
5. Starts the service with a small share of the machine (Docker Compose: 1 GiB of memory and 1 CPU at most; Kubernetes: requests of 256 MiB and 0.2 CPU), waits for readiness, and checks that every secret loads properly.
6. Saves non-secret flags to `/opt/ai-review/setup.env` so later `--upgrade`, `--verify`, `--agent-pack`, and `--uninstall` runs reuse them automatically.
7. Ends with `done: Tier 3 installed; the service runs`, or with `stopped: --install did not finish` after the error that stopped it.

Later, `--upgrade` creates the application again when its sign-in addresses change—another list of `--agents`, or a changed `local_reviews.mcp.callback_ports`—because GitLab cannot change them in place, and when you give another `--oauth-group`, which moves it to that group. The new application has a new ID: the script writes it into `defaults.yaml` and tells you to write the agent packs again. The old application is removed only after the upgrade has finished. If the upgrade stops before the service is restarted, the script removes the new application again and the old one keeps working. If it stops later, the restarted service may already use the new one: the script keeps it and says so; run `--upgrade` again to finish, which removes the old one, and finishes a move between the tiers that stopped this way. To go back instead, run `--upgrade --tier <tier>` with the tier you came from: the script puts your settings of that tier back from `defaults.yaml.bak` and moves the installation back. If that stops too, run the same command again. A move to Tier 2 needs `GITLAB_OWNER_TOKEN` to remove the OAuth applications; without it the script stops before it changes anything, and so does `--uninstall` when there are applications to remove. `--uninstall` removes the replaced applications first and the one the service uses last, once the service is gone. If GitLab refuses to remove one, `--uninstall` stops and keeps `setup.env`, which remembers it: run `--uninstall` again once it can be removed. Until the move is finished, `--verify`, `--agent-pack`, and `--uninstall` work on the tier the move installed and warn that it is not finished. An upgrade without `GITLAB_OWNER_TOKEN` still finishes, also when you leave the token empty at its question; it only warns that old applications are left for an upgrade with the token.

**Secrets input:** Export secrets as environment variables rather than passing them on the command line; any unset required secret is prompted interactively without echoing input:

| Variable | Required | Value |
|---|---|---|
| `GITLAB_API_TOKEN` | yes | Bot user's `api`-scoped token from Step 2 |
| `AI_REVIEW_SIGNING_KEY` | no | Signs the marks the service writes into GitLab (who asked for a review, the brief it answered) so nobody can forge them. Auto-generated if omitted (64 hexadecimal characters); at least 32 characters if you set it. Re-running `--install` or `--upgrade` keeps the stored key. Keep it: a new key no longer verifies the marks of earlier reviews |
| `GITLAB_OWNER_TOKEN` | yes, when the application is created or removed | Your own `api`-scoped token with the **Owner** role in the `--oauth-group` group; used only to create and remove the OAuth application and **never stored** |

**Options:**

| Option | Required for | Value |
|---|---|---|
| `--tier 3` | All Tier 3 installs | Without it, `--install` installs Tier 2 |
| `--image` | All installs | `<reviewer image>:<image tag>`; the script runs it pinned by its digest |
| `--gitlab-url` | All installs | Your GitLab's address as the service reaches it |
| `--oauth-group` | All Tier 3 installs | The GitLab group that owns the OAuth application, by its path, for example `my-group`. Asked by `--install` when not given |
| `--agents` | All Tier 3 installs | The coding agents your developers use, comma-separated, for example `claude-code,cursor` (the values are listed below). When not given, the script lists them and asks |
| `--service-url` | Docker Compose (Kubernetes: default `https://<host>`) | The service's address as the developers' agents reach it, for example `https://ai-review.example.com`. Asked by `--install` when not given |
| `--env NAME=value` | Optional, repeatable | A plain environment variable of the service, for example `--env LOG_LEVEL=DEBUG` |

`--webhook-group` is refused: Tier 3 has no comment webhooks.

**The coding agents (`--agents`):**

| Value | Agent |
|---|---|
| `claude-code` | Claude Code |
| `openai-codex` | OpenAI Codex |
| `copilot` | GitHub Copilot (VS Code and Copilot CLI) |
| `cursor` | Cursor (Grok Build desktop app) |
| `gemini-cli` | Gemini CLI |
| `kiro` | Kiro |
| `devin` | Devin Desktop and Devin CLI |
| `junie` | JetBrains Junie |
| `opencode` | OpenCode |
| `kilo-code` | Kilo Code |
| `cline` | Cline |
| `goose` | Goose |

Name only the agents your developers use: each one adds its sign-in addresses to the GitLab OAuth application. To add an agent later, run `--upgrade --agents` with the whole new list.

**On a single host with Docker Compose**, run on the service's Linux host:

```sh
export GITLAB_API_TOKEN=<the bot's api token>          # or leave these out and type them when asked
export GITLAB_OWNER_TOKEN=<your own api token, Owner of the group>
./setup-compose.sh --install --tier 3 --image <reviewer image>:<image tag> \
  --gitlab-url https://gitlab.example.com --service-url https://ai-review.example.com \
  --oauth-group <group> --agents claude-code
```

The service binds to `127.0.0.1:8080` by default (override with `--listen` and `--port`); `/opt/ai-review` also holds `Caddyfile.example` for the TLS reverse proxy.

**On Kubernetes with Helm**, run from a machine where `kubectl` and `helm` reach the cluster:

```sh
export GITLAB_API_TOKEN=<the bot's api token>
export GITLAB_OWNER_TOKEN=<your own api token, Owner of the group>
./setup-k8s.sh --install --tier 3 --image <reviewer image>:<image tag> \
  --gitlab-url https://gitlab.example.com --oauth-group <group> --agents claude-code \
  --host ai-review.example.com --ingress-class nginx --tls-secret ai-review-tls --values my-values.yaml
```

The chart's `NetworkPolicy` needs only GitLab's addresses (`networkPolicy.egress.gitlab` in `my-values.yaml`) and the namespace of your ingress controller (`networkPolicy.ingressFrom`): Tier 3 calls no model, and GitLab never calls the service.

**On AWS (Amazon EKS)**, run where `kubectl`, `helm`, and the aws CLI reach the cluster and the account; `setup-aws.sh` takes the same options plus `--aws-region` and `--role-arn`; the secrets go to AWS Secrets Manager:

```sh
export GITLAB_API_TOKEN=<the bot's api token>
export GITLAB_OWNER_TOKEN=<your own api token, Owner of the group>
./setup-aws.sh --install --tier 3 --image <reviewer image>:<image tag> \
  --gitlab-url https://gitlab.example.com --oauth-group <group> --agents claude-code --host ai-review.example.com \
  --aws-region eu-central-1 --role-arn <role ARN> --values my-values.yaml
```

**GitLab at two addresses (`gitlab_public_url`).** The service tells each developer's agent where to sign in: by default at `--gitlab-url`, the address the service itself reaches GitLab at. The agent's app then opens that address in the developer's browser, where it must work, and the OAuth standard (RFC 8414) asks the app to refuse a GitLab that names another address as its own. GitLab names its `external_url`, the address you see in the browser when you use GitLab. So the agents' sign-in works only when it goes to that address.

Set `local_reviews.mcp.gitlab_public_url` when the service reaches GitLab at any other address:

| Your situation | `--gitlab-url` (the service) | `gitlab_public_url` (the developers) |
|---|---|---|
| The service and the developers use the same GitLab address | `https://gitlab.example.com` | not set |
| The service reaches GitLab inside your network, by an internal name or address | `http://gitlab.internal:8080` | `https://gitlab.example.com` |
| The service runs in the same Kubernetes cluster as GitLab and uses its service name | `http://gitlab-webservice-default.gitlab:8181` | `https://gitlab.example.com` |
| GitLab and the service on one machine, the service in a container (`localhost` in a container is the container itself) | `http://<the machine's IP address>` | `http://localhost`, or the address the developers use |

Set it to GitLab's `external_url` exactly as developers type it, with no path. Then run `./setup-compose.sh --upgrade` (or `setup-k8s.sh` / `setup-aws.sh`). `--verify` prints the address the agents sign in at: `the agents sign in with GitLab at <address>`. If that is not the address your developers use, set or correct `gitlab_public_url`.

#### Tier 3, Step 5: Put HTTPS in front of the service

Tier 3 accepts only HTTPS: every request that arrives over plain HTTP gets `403 https-required`, except the health probes `/healthz` and `/readyz`. Terminate TLS in front of the service:

- **Docker Compose:** a TLS reverse proxy on the same host, for example Caddy with `/opt/ai-review/Caddyfile.example`, forwarding the service's host name to `127.0.0.1:8080` (or your `--port`).
- **Kubernetes and EKS:** the ingress controller, with the TLS Secret you passed (`--tls-secret`) or your ALB certificate.

The service trusts the proxy's `X-Forwarded-Proto` header (`FORWARDED_ALLOW_IPS` in the bundles): the Compose port is published on `127.0.0.1` only, and on Kubernetes the chart's network policy admits only the ingress controller. If you switch the network policy off, set the chart value `forwardedAllowIps` to the addresses of your ingress controller's pods.

#### Tier 3, Step 6: Verify the service

```sh
./setup-compose.sh --verify          # or setup-k8s.sh / setup-aws.sh; make service-verify
```

The script checks the service at its address, through your proxy, the way the developers' agents reach it:

```text
https://ai-review.example.com/readyz: ready
https://ai-review.example.com/.well-known/oauth-protected-resource/mcp: the agents sign in with GitLab at https://gitlab.example.com
done: the service answers as it should
```

Otherwise it names what is wrong and ends with `stopped: --verify did not finish`—for example `the resource is http://…/mcp … the TLS proxy does not send X-Forwarded-Proto: https`, or `the agents sign in at <address>, not at <address>` when the running service does not yet use the `gitlab_public_url` you set (run `--upgrade`).

#### Tier 3, Step 7: Give your developers the agent packs

An agent pack holds, for one coding agent, the `ai-review` instructions in that agent's format, its MCP configuration (the service's address and the Application ID—no secret), and a short README for the developer. Write the pack of each agent your team uses into the project, then commit it:

```sh
./setup-compose.sh --agent-pack <agent> --project <your project's folder>
```

- `--agent-pack list` prints the agents of this installation (`--agents`), one per line: the value to give `--agent-pack`, then the agent's name.
- `--approval` also lets the agent call `ai_review_brief`, which only reads, without asking, where the agent allows it in a project file. `ai_review_submit`, which posts, is always shown to the developer first.
- `--private-network` (Gemini CLI only) allows sign-in with a GitLab on a private address.
- Cline and Goose read MCP servers only from the developer's own settings: for them the script prints the entry and where it goes.
- The script replaces only files it wrote itself and that nobody has changed since (`.ai-review/agent-packs.json` records them). A new reviewer image may bring new instructions: write the packs again after each `--upgrade --image`.

#### Tier 3, Step 8: Stop merges on open findings (optional)

Tier 3 has no pipeline gate. To stop merges while a finding at or above the project's severity threshold is open, switch on GitLab's merge check **All threads must be resolved**. Every such finding has an open thread, so the MR cannot merge until each thread is fixed and resolved, or answered. The check also counts people's own threads, and it does not prove that the latest commit was reviewed; teams that need that proof use Tier 1 or Tier 2.

- **One project:** **Settings → Merge requests → Merge checks → All threads must be resolved**. Off by default.
- **A whole group** (GitLab Premium or Ultimate): a group Owner sets it under the group's **Settings → General → Merge requests → Merge checks**; its subgroups and projects cannot switch it off.

**Verify end-to-end operation:**

- [ ] The install printed `secrets (…): … ok` for every secret and ended with `done: Tier 3 installed; the service runs`.
- [ ] `--verify` ends with `done: the service answers as it should`.
- [ ] A developer with the Developer role starts `ai-review` in their agent on an MR, signs in with GitLab in the browser, and gets threads and the **AI review** comment, which names them as the one who asked for the review.

### Move between Tier 2 and Tier 3

Moving between Tier 2 and Tier 3 changes only the Review Service: the bot user, its token, the data volume, and your projects' `ai-review-rules.yaml` files stay. Because the threads, their findings, and the state in the summary note are the same in both tiers, open MRs keep their findings, and the next review in the other tier continues from them. Your setup script moves the installation with `--upgrade --tier <tier>`; without `--tier`, `--upgrade` keeps the installed tier, and `--install` refuses to change the tier of an existing installation. The script never changes your GitLab CI/CD variables.

#### Move Step 1: Run the setup script with Tier 3

Use the setup scripts of the reviewer image you move to: the scripts of an earlier image have no `--tier`. On your Linux administration host (for Docker Compose, the service's host), extract them into a new folder and run the script there:

```sh
docker run --rm -v "$PWD:$PWD" -w "$PWD" --user "$(id -u):$(id -g)" <reviewer image>:<image tag> \
  ai-review deploy-files --output ai-review-setup-<image tag>
cd ai-review-setup-<image tag>/setup
./setup-compose.sh --upgrade --tier 3 --image <reviewer image>:<image tag> \
  --oauth-group <group> --agents claude-code                                    # or setup-k8s.sh / setup-aws.sh
```

Run the later Move steps in the same folder.

`--oauth-group` and `--agents` are the options of Tier 3, Step 4, with the same values; the script asks for them when not given, and for `GITLAB_OWNER_TOKEN` when it is not exported. The script performs five actions:

1. Keeps your Tier 2 settings as `/opt/ai-review/defaults.yaml.bak`.
2. Creates the GitLab OAuth application in the `--oauth-group` group for the `--agents`, and writes a new `defaults.yaml` from the image's Tier 3 template with the application's ID.
3. Generates `AI_REVIEW_SIGNING_KEY` and removes the secrets only Tier 2 used: `AI_REVIEW_MODEL_API_KEY`, `GITLAB_WEBHOOK_SECRET`, and `GITLAB_READ_TOKEN`.
4. Restarts the service as Tier 3, with Tier 3's small share of the machine.
5. Removes the comment webhooks it created; it asks for `GITLAB_MAINTAINER_TOKEN` (your own `api`-scoped token with the Maintainer role on the projects; **never stored**).

#### Move Step 2: Carry over your settings

Tier 3 uses these Tier 2 settings with the same meaning: `projects`, `review.severity_threshold`, `review.focus`, `ignore`, `network`, and `secrets`. Copy the lines you changed from `/opt/ai-review/defaults.yaml.bak` into `/opt/ai-review/defaults.yaml`—only these: the script refuses Tier 2's other settings in a Tier 3 file—then run `./setup-compose.sh --upgrade` again.

#### Move Step 3: Verify the service

Run `./setup-compose.sh --verify`: it must end with `done: the service answers as it should`, after the line naming your GitLab. The TLS reverse proxy of your Tier 2 installation serves Tier 3 unchanged.

#### Move Step 4: Switch off the AI review jobs

Remove the `ai-review` job from your projects' `.gitlab-ci.yml` and delete the group CI/CD variable `AI_REVIEW_SERVICE_URL`. Tier 3 has no CI job. To stop merges on open findings, switch on the merge check **All threads must be resolved** (**Settings → Merge requests → Merge checks**).

#### Move Step 5: Give your developers the agent packs

Write the pack of each agent your team uses into each project and commit it:

```sh
./setup-compose.sh --agent-pack <agent> --project <your project's folder>
```

`--agent-pack list` prints the agents of this installation, one per line: the value to give `--agent-pack`, then the agent's name.

#### Move back to Tier 2

```sh
export AI_REVIEW_MODEL_API_KEY=<the provider's key>     # not needed for Bedrock, Vertex AI or Entra ID
./setup-compose.sh --upgrade --tier 2 --adapter <adapter> --model <model id> --webhook-group <group>
```

The script keeps the Tier 3 settings as `defaults.yaml.bak`, writes a new Tier 2 `defaults.yaml` for your adapter and model, removes `AI_REVIEW_SIGNING_KEY` and the GitLab OAuth application (with `GITLAB_OWNER_TOKEN`), generates a new `GITLAB_WEBHOOK_SECRET`, and creates the comment webhooks again for the group you give (with `GITLAB_MAINTAINER_TOKEN`). Copy your settings back from `defaults.yaml.bak` as in Move Step 2. Then add the `ai-review` job to your projects' `.gitlab-ci.yml` and the group CI/CD variable `AI_REVIEW_SERVICE_URL = https://<the service's host name>` again, and remove the agent packs from your projects. Findings and threads stay. A later move back to Tier 3 generates a new signing key, which no longer verifies the marks of earlier Tier 3 reviews: the service then no longer knows who asked for them.

### Migrate from Tier 1 to Tier 2

Migrating moves all bot tokens, model keys, and installation settings from GitLab CI/CD variables into the Review Service. Your group ends up with one CI/CD variable (`AI_REVIEW_SERVICE_URL`), while your bot user, reviewer image, dedicated runner, `.gitlab-ci.yml` jobs, and `ai-review-rules.yaml` files remain unchanged. Because MR review state lives in GitLab, ongoing MRs continue seamlessly, and Tier 1 continues reviewing until Migration Step 5.

#### Migration Step 1: Check Tier 2 prerequisites

Verify all Tier 2 [Prerequisites](#prerequisites): a service platform, a Linux administration machine with Docker, a hostname with a TLS certificate, and the required network paths.

#### Migration Step 2: Record your Tier 1 values

Open your GitLab group's **Settings → CI/CD → Variables** (retrieve masked secret values from your password store or issue new ones) and map each setting:

| Tier 1 variable | In Tier 2 |
|---|---|
| `GITLAB_API_TOKEN`, `GITLAB_READ_TOKEN`, `AI_REVIEW_MODEL_API_KEY` | Environment variables of the same name when running the setup script (stored as service secrets) |
| `AI_REVIEW_MODEL_ADAPTER`, `AI_REVIEW_MODEL`, `AI_REVIEW_VERIFIER_MODEL`, `AI_REVIEW_MODEL_REGION`, `AI_REVIEW_MODEL_CONTEXT_WINDOW` | Setup script flags `--adapter`, `--model`, `--verifier-model`, `--region`, `--context-window` |
| `AI_REVIEW_MODEL_BASE_URL` | Azure OpenAI and `openai_compatible`: `--endpoint-host <its host>` and `--env AI_REVIEW_MODEL_BASE_URL=<it>`. Other providers: `model.connection.base_url` in `defaults.yaml`, plus its host in `network.allowed_hosts` |
| `AI_REVIEW_MODEL_PROJECT`, `AI_REVIEW_PROJECT_FILE`, `LOG_LEVEL` | `--env NAME=value` |
| `AI_REVIEW_TRIAGE_MODEL`, `AI_REVIEW_MAX_INPUT_TOKENS`, `AI_REVIEW_MAX_OUTPUT_TOKENS`, `AI_REVIEW_MAX_CONCURRENCY`, `AI_REVIEW_MAX_WORKSPACE_MB` | Lines of `/opt/ai-review/defaults.yaml`: `model.triage_model`, `budget.per_review.max_input_tokens`, `budget.per_review.max_output_tokens`, `model.max_concurrency_per_review`, `review_process.max_workspace_mb` (step 4) |
| `AWS_*`, `GOOGLE_APPLICATION_CREDENTIALS`, `AZURE_*` | None—the service authenticates with its own IAM role or cloud workload identity |

#### Migration Step 3: Install the Review Service

Do Tier 2, step 4 and step 5 using the values recorded in Migration Step 2, the same `<reviewer image>:<image tag>` as your Tier 1 jobs, and passing `--webhook-group` to enable comment commands.

#### Migration Step 4: Align defaults.yaml with Tier 1 settings

Tier 1 automatically reviewed every project containing the `ai-review` job, whereas the Tier 2 template defaults to `projects.enabled_by_default: false`. Edit `/opt/ai-review/defaults.yaml` on the setup host for any Tier 1 setting you customized:

| Line | Change |
|---|---|
| `enabled_by_default: false`, under `projects:` | `true` |
| `max_concurrency_per_review: 4`, under `model:` | Value of `AI_REVIEW_MAX_CONCURRENCY` |
| `per_review: { max_input_tokens: 300000, max_output_tokens: 100000, …`, under `budget:` | Values of`AI_REVIEW_MAX_INPUT_TOKENS`, `AI_REVIEW_MAX_OUTPUT_TOKENS` |
| `max_workspace_mb: 1024`, under `review_process:` | Value of `AI_REVIEW_MAX_WORKSPACE_MB` |
| Add a new line `triage_model: <AI_REVIEW_TRIAGE_MODEL>` under `model:` | — |

Apply with `./setup-compose.sh --upgrade` (or `setup-k8s.sh` / `setup-aws.sh`). See The settings file (`defaults.yaml`) for additional Tier 2 options such as budget.daily.

#### Migration Step 5: Switch CI jobs to the Review Service

Check service health (Tier 2, Step 6), then add the group CI/CD variable `AI_REVIEW_SERVICE_URL = https://<the service's host name>` (unmasked, unprotected). From the next pipeline onward, `ai-review` jobs delegate to the Review Service; your runner needs no changes.

#### Migration Step 6: Delete the Tier 1 variables

On the same group CI/CD variables page, delete every variable listed in Migration Step 2 and keep only `AI_REVIEW_SERVICE_URL`. Although CI jobs ignore those variables once `AI_REVIEW_SERVICE_URL` is set, leftover tokens remain readable by anyone who can modify a pipeline.

#### Roll back to Tier 1

Delete `AI_REVIEW_SERVICE_URL` and restore the variables from Migration Step 2. Existing MRs keep their full review state.

### Upgrade, reconfigure, and uninstall

**Tier 1.**

- **Upgrade:** Build the new release with a new image tag ([Build the reviewer image](#build-the-reviewer-image)) and update image: name: in each project's `.gitlab-ci.yml`. To upgrade all projects at once, generate the job using `ai-review ci-template --image '$AI_REVIEW_IMAGE'` and set a group CI/CD variable `AI_REVIEW_IMAGE = <reviewer image>:<image tag>`. Confirm the runner's `allowed_images` permits the new image.
- **Reconfigure:** Edit group CI/CD variables ([Tier 1: CI/CD variables](#tier-1-cicd-variables)) or a project's `ai-review-rules.yaml`; the next pipeline picks up the change.
- **Uninstall:** Remove the `ai-review` job from your projects and delete the CI/CD variables.

**Tiers 2 and 3.**

All operator-managed files live in `/opt/ai-review` on the setup machine and in your secret store. Apply any change by running your setup script with `--upgrade`, which validates `defaults.yaml`, applies updates, and restarts the service (in Tier 2, in-flight reviews resume from their last completed step). `--upgrade` keeps the installed tier; `--tier <tier>` moves the installation to the other one:

| To change | Do, then `--upgrade` |
|---|---|
| The settings (model, budgets, project defaults; in Tier 3 `local_reviews`) | Edit `/opt/ai-review/defaults.yaml` then run `--upgrade`|
| The tier | `--tier 2` or `--tier 3`, with the options that write the new tier's file |
| Reviewer image | `--image <reviewer image>:<new image tag>` |
| A secret | Export the updated environment variable (e.g. `GITLAB_API_TOKEN=<new token>`) for the run |
| An environment variable | `--env NAME=value` |
| Another option of `--install` | Pass it again (`--port`, `--host`, `--values`, …) |

Tier 2: also update the image version in your projects' `.gitlab-ci.yml` (`image: name`: or `AI_REVIEW_IMAGE`) to match the service— `--upgrade` does not modify project repositories. Tier 3: a new image may change the agent packs; write them again with `--agent-pack <agent> --project <your project's folder>`.

A new version may drop or rename a setting. Then `--upgrade` stops before it changes anything and names the line,
for example `defaults.yaml line 50: 'triggers.pipeline' is not a known setting`. Compare your file with a fresh
one (`ai-review config init`, see [Write the file](#generate-the-file)), delete or change the lines named, and run `--upgrade` again.

**Backups:** Snapshot the `ai-review-data` volume  (Docker Compose) or the `ai-review` PersistentVolumeClaim (Helm). Because each MR's review state is stored in GitLab, a fresh service instance can continue reviewing without the old database.

**Uninstall:** Run  `./setup-compose.sh --uninstall` (or `setup-k8s.sh`, `setup-aws.sh`). It deletes webhooks it created, stops and removes the service and its secrets, and preserves `/opt/ai-review/defaults.yaml` and the data volume (printing removal commands). In Tier 3 it also removes the GitLab OAuth application (with `GITLAB_OWNER_TOKEN`). Finally, Tier 2: delete the group CI/CD variable `AI_REVIEW_SERVICE_URL`; Tier 3: remove the agent packs from your projects.

## Configuration

### Tier 1: CI/CD variables

Tier 1 has no `defaults.yaml` file; installation-level settings are defined entirely through CI/CD variables set on the GitLab group (or overridden on a specific project). Repository-level behavior (enabling/disabling, strictness, team rules, ignored files) lives in
[`ai-review-rules.yaml`](#project-settings-ai-review-rulesyaml), , read from each MR's target branch.

**GitLab**

| Variable | Required | Value | Default |
|---|---|---|---|
| `GITLAB_API_TOKEN` | yes | Bot user's `api`-scoped token (Masked, Environment: `ai-review`)| — |
| `GITLAB_READ_TOKEN` | no | Bot user's `read_repository`-scoped token, used solely for cloning (Masked, Environment: `ai-review`) | `GITLAB_API_TOKEN` |

**Model**

| Variable | Required | Value | Default |
|---|---|---|---|
| `AI_REVIEW_MODEL_ADAPTER` | yes | `anthropic`, `openai`, `gemini`, `bedrock`, `azure_openai`, `vertex` or `openai_compatible` | — |
| `AI_REVIEW_MODEL` | yes | Model ID as named by the provider. Bedrock: model or inference profile ID or ARN. Azure OpenAI: deployment name | — |
| `AI_REVIEW_VERIFIER_MODEL` | no | Model that double-checks findings before posting (same provider) | `AI_REVIEW_MODEL` |
| `AI_REVIEW_TRIAGE_MODEL` | no | Model that plans the review in one short call (a cheaper model works here) | `AI_REVIEW_MODEL` |
| `AI_REVIEW_MODEL_API_KEY` | see the table in [step 4](#4-tier-1-step-4-configure-cicd-variables) | Provider API key (Masked, Environment: `ai-review`) | — |
| `AI_REVIEW_MODEL_BASE_URL` | see [step 4](#4-tier-1-step-4-configure-cicd-variables) | Endpoint URL; for other providers, replaces the default endpoint (e.g., company proxy) | The provider's endpoint |
| `AI_REVIEW_MODEL_REGION` | `bedrock`, `vertex` | Bedrock: the AWS region, e.g. `eu-central-1`. Vertex AI: the location, e.g. `europe-west4`, or `global` | — |
| `AI_REVIEW_MODEL_PROJECT` | `vertex` | Google Cloud project id | — |
| `AI_REVIEW_MODEL_CONTEXT_WINDOW` | `openai_compatible` | Served model's context window in tokens, e.g., `131072` (server must support tool calling) | — |

Any variable that does not apply to the chosen adapter halts the job with an explicit error naming it, preventing stale configuration from being mistaken for active settings.

Cloud credentials (without an API key):

| Adapter | Credentials | How to give them in Tier 1 |
|---|---|---|
| `bedrock` | AWS | `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY` (Masked), or an IAM role on the runner host granting only `bedrock:InvokeModel` and `bedrock:InvokeModelWithResponseStream` |
| `vertex` | Google Cloud | `GOOGLE_APPLICATION_CREDENTIALS` as a File-type variable holding a service account key or Workload Identity Federation config |
| `azure_openai` without `AI_REVIEW_MODEL_API_KEY` | Microsoft Entra ID | `AZURE_TENANT_ID`, `AZURE_CLIENT_ID` and `AZURE_CLIENT_SECRET`  (Masked), or a managed identity on the runner host|

**Limits** (see [Token and time budgeting](README.md#token-and-time-budgeting))

| Variable | Value | Default |
|---|---|---|
| `AI_REVIEW_MAX_INPUT_TOKENS` | Max input tokens per review (prompt-cached tokens count at one-tenth); reaching it posts a partial review | `300000` |
| `AI_REVIEW_MAX_OUTPUT_TOKENS` | Max output tokens per review | `100000` |
| `AI_REVIEW_MAX_CONCURRENCY` | Max simultaneous model calls per review; lower if hitting rate limits | `4` |
| `AI_REVIEW_MAX_WORKSPACE_MB` | Disk space limit for the review's Git clone, in MB | `1024` |

A review takes at most 30 minutes; if the CI job timeout is shorter than **33 minutes**, the review ends **3 minutes** before the job does.

**Other**

| Variable | Value | Default |
|---|---|---|
| `AI_REVIEW_PROJECT_FILE` | Path to the project settings file relative to the repository root | `ai-review-rules.yaml` |
| `LOG_LEVEL` | Job log detail: `INFO` logs every review step and model call with tokens and requested tools ([example](README.md#what-the-job-log-shows)). `WARNING` or `ERROR` prints only verdicts and problems; DEBUG adds every HTTP request to GitLab and the model | `INFO` |
| `AI_REVIEW_SERVICE_URL` | Tier 2 only: Review Service URL. When set, jobs ask the service instead of reviewing locally and ignore all model variables | — |

Do not set `GITLAB_URL` or `GIT_STRATEGY`—the ai-review job template automatically sets `GITLAB_URL` to your GitLab address and `GIT_STRATEGY` to none. Every project containing the job is reviewed unless it sets enabled: false in `ai-review-rules.yaml`.

### Tier 2: Review Service configuration

The Review Service is configured in four places: secrets, environment variables, container directories, and the settings file (`defaults.yaml`). The setup scripts configure all four (see [Install Tier 2](#install-tier-2)); apply any change by running your setup script with `--upgrade`.

#### Secrets

| Name | Required | Value |
|---|---|---|
| `GITLAB_API_TOKEN` | yes | Bot user's `api`-scoped token |
| `GITLAB_WEBHOOK_SECRET` | yes | Long random string (generated at install if unset) sent by project webhooks with every comment and validated by the service; written into webhooks by `--webhook-group` |
| `GITLAB_READ_TOKEN` | no | Bot user's `read_repository`-scoped token, used exclusively for cloning |
| `AI_REVIEW_MODEL_API_KEY` | depends on the provider | Provider API key (not for Bedrock, Vertex AI, or Azure OpenAI with Entra ID). Matches the name set in `model.connection.api_key_env`|

The service loads its secrets once at startup from the backend named in `secrets.provider`. Run `ai-review secrets` check inside the running container to verify every secret (prints each name with `ok` or the problem, never a value).

| `secrets.provider` | Where each secret is read | How you store it | Provider config keys |
|---|---|---|---|
| `environment` | Environment variable of that name | `setup-compose.sh`: `/opt/ai-review/service.env`. `setup-k8s.sh`: the Secret `ai-review-env` (`existingSecret`) | — |
| `kubernetes` | The file `<directory>/<name>` from a mounted Kubernetes Secret volume | Helm: a Secret named in `secretFiles.secretName`, mounted at `directory` | `directory`: where it is mounted, e.g. `/var/run/secrets/ai-review` |
| `vault` | Field `<name>` in a KV v2 secret in Vault or OpenBao; Helm mounts the service account's projected token at `token_file` | `vault kv put <mount>/<path> GITLAB_API_TOKEN=… …` | `address`, `auth_method` (`kubernetes` or `jwt`), `auth_mount`, `role`, `token_file` (the pod's projected token), `mount`, `path`; optional `namespace`, `ca_file` |
| `aws` | Key `<name>` of the JSON object in an AWS Secrets Manager secret, read via pod or instance IAM role | `setup-aws.sh` | `region`, `secret_id`; optional `endpoint` (e.g. a VPC endpoint) |

When using any provider other than `environment`, a secret that is also present as an environment variable is rejected so there is only ever one source. If a secret store fails to answer at startup, the service retries three times within roughly 10 seconds before refusing to start. To apply a rotated secret, export the new value and run `--upgrade` (with Vault, update the secret in Vault and run `--upgrade`).

#### Environment variables

| Variable | Required | Value | Default |
|---|---|---|---|
| `GITLAB_URL` | yes | Your GitLab's address, for example `https://gitlab.example.com` | — |
| `AI_REVIEW_DEFAULTS_FILE` | yes | Path of `defaults.yaml` inside the container (set to `/config/defaults.yaml` by Compose and Helm bundles) | — |
| `AI_REVIEW_MODEL_BASE_URL` | `azure_openai`, `openai_compatible` | The endpoint's URL | — |
| `AI_REVIEW_MODEL_PROJECT` | `vertex` | The Google Cloud project id | — |
| `AI_REVIEW_OIDC_ISSUER` | no | GitLab's external address when the service reaches GitLab at a different address (CI ID tokens are signed with the external address) | `GITLAB_URL` |
| `AI_REVIEW_OIDC_AUDIENCE` | no | Expected JWT audience of CI job ID tokens | `ai-review` |
| `AI_REVIEW_PROJECT_FILE` | no | Project settings filename | `ai-review-rules.yaml` |
| `AI_REVIEW_DATA_DIR` | no | Persistent data volume path | `/data` |
| `AI_REVIEW_WORK_DIR` | no | Scratch directory for review repository clones | `/work` |
| `LOG_LEVEL` | no | `DEBUG`, `INFO`, `WARNING` or `ERROR`. Outputs one JSON object per line; `INFO` includes a line per review step and model call with tokens; `DEBUG` adds every HTTP request to GitLab and the model | `INFO` |
| `PORT` | no | Listening port inside the container | `8080` |

The setup scripts set `GITLAB_URL` from `--gitlab-url` and every other one from `--env NAME=value`.

#### Container directories

The container's root filesystem is read-only; only the three writable paths below accept writes (configured automatically by the Compose and Helm bundles):

| Path | What is there | Kind |
|---|---|---|
| `/data` | SQLite database (`ai-review.db`) and daily backups (`backups/`) | Persistent block storage (not NFS), ~2 GiB |
| `/work` | One folder per active review holding its Git clone (deleted when done) | Scratch, about 6 GiB |
| `/tmp` | Temporary files | Small, in memory |
| `/config/defaults.yaml` | Settings file mounted from `/opt/ai-review/defaults.yaml` | Read-only |

The root filesystem is read-only; only these folders are writable. The Helm chart and the Compose bundle set
them up.

#### The settings file

`defaults.yaml` holds all installation-wide settings and project defaults. Every setting must be present, and there is no built-in default model.

##### Generate the file

At install time, the setup script creates `/opt/ai-review/defaults.yaml` via `ai-review config init`, filling in the model block for your adapter and required hosts in `network.allowed_hosts`, validating the output, and never overwriting an existing file. To generate one manually (for example, to compare after an upgrade):

```sh
docker run --rm <reviewer image>:<image tag> ai-review config init --adapter <adapter> --model <model id>
```

It prints to stdout; pass `--output <file>` to write a file. It accepts the same generator flags as `--install` (Tier 2, Step 5)

##### Update settings

Edit `/opt/ai-review/defaults.yaml` and run your setup script with `--upgrade`. The script validates the file first (`ai-review config validate`), aborting with zero changes if an error is found, then restarts the service (in-flight reviews resume automatically).

##### Settings reference

**`version`**: always `1`.

**`model`**: The installation's single model provider and model IDs.

| Setting | Value |
|---|---|
| `model.adapter` | `anthropic`, `openai`, `gemini`, `bedrock`, `azure_openai`, `vertex` or `openai_compatible` |
| `model.model` | Primary review model ID |
| `model.verifier_model` | Verification model ID (same provider; may be identical to `model.model`)|
| `model.triage_model` | Optional: the model that plans the review. Default: `model.model` |
| `model.max_concurrency_per_review` | Max simultaneous model calls per review, e.g. `4` |
| `model.context_window_tokens` | Optional model's context window in tokens. Default `128000` (for `openai_compatible` see below) |
| `model.max_output_tokens` | Optional max output tokens in one response. Default `16384` |
| `model.connection` | Adapter-specific connection fields (table below) |

`model.connection` never holds literal secrets; keys ending in `_env` reference the environment/secret name (`config init` uses Tier 1 names)

| Adapter | `model.connection` |
|---|---|
| `anthropic`, `openai`, `gemini` | `api_key_env`: the variable with the API key. Optional `base_url`: replaces the provider's endpoint |
| `bedrock` | `region`: the AWS region. Optional `base_url`. Credentials come from AWS's usual sources: a role of the pod or machine, or `AWS_*` variables |
| `azure_openai` | `endpoint_env`: the variable with the endpoint URL. Optional `api_key_env`; without it, Microsoft Entra ID is used. Optional `entra_scope`: the token scope, default `https://cognitiveservices.azure.com/.default` |
| `vertex` | `project_env`: the variable with the Google Cloud project id. `location`: e.g. `europe-west4` or `global`. Optional `base_url`. Credentials come from Google's usual sources |
| `openai_compatible` | `base_url_env`: the variable with the server's URL. Optional `api_key_env`. `capabilities: { tool_calling: true, context_window_tokens: <n> }`: the server must support tool calling |

**`network.allowed_hosts`**: External hosts the service may contact besides GitLab (model endpoint plus sign-in hosts for Bedrock/Vertex AI). The service refuses any model URL whose host is not listed. Mirror this list in your firewall or egress proxy (see [Network](#network)).

**`projects.enabled_by_default`**: `false`: requires projects to opt in with `enabled: true` in its
`ai-review-rules.yaml`. `true` reviews every project unless it sets `enabled: false`.

**`budget`**: token and time limits (see [Budgeting](README.md#token-and-time-budgeting)).

| Setting | Meaning | Template |
|---|---|---|
| `budget.per_review.max_input_tokens` | Input tokens one review may use (prompt-cached tokens count at 1/10); reaching it posts a partial review| `300000` |
| `budget.per_review.max_output_tokens` | Output tokens one review may use | `100000` |
| `budget.per_review.timeout_min` | Minutes one review may take | `30` |
| `budget.per_question.max_input_tokens` | Input tokens one answer to `/ai-review ask` may use | `200000` |
| `budget.per_question.max_output_tokens` | Output tokens of one answer | `10000` |
| `budget.per_question.timeout_min` | Minutes one answer may take | `5` |
| `budget.daily.max_input_tokens` | Total input tokens per day across all reviews and answers; when exhausted, new reviews wait until reset and jobs pass with a warning | `10000000` |
| `budget.daily.max_output_tokens` | Output tokens of one day | `1000000` |
| `budget.daily.resets_at` | When the day starts, in UTC, quoted: `"HH:MMZ"` | `"00:00Z"` |

**`concurrency`** and **`review_process`**:

| Setting | Meaning | Template |
|---|---|---|
| `concurrency.max_reviews` | Reviews at the same time; more wait in a queue. Each one adds about 0.7 GiB of memory (see [Sizing](#sizing)) | `5` |
| `concurrency.max_questions` | Concurrent  `/ai-review ask` answers | `2` |
| `review_process.max_memory_mb` | Memory cap per isolated review process; exceeding stops the review and reports an error | `1024` |
| `review_process.max_workspace_mb` | Disk space cap for one review's Git clone | `1024` |

**`retention`** (reviews themselves persist in GitLab):

| Setting | Meaning | Template |
|---|---|---|
| `retention.review_details_days` | Findings, model conversations, and Q&A answers | `90` |
| `retention.review_records_days` | Per-review summary lines and daily token totals for reporting | `400` |
| `retention.backups_kept` | Daily SQLite backups stored in `/data/backups` | `2` |

**`triggers`**, **`review`**, **`gate`** and **`ignore`**: Default project settings inherited by every repository unless overridden in `ai-review-rules.yaml` (see [Every project
setting](#every-project-setting)).

**`secrets`**: Secret store provider and settings (see [Secrets](#secrets)).

### Tier 3: Review Service configuration

A Tier 3 service is configured in the same four places as Tier 2—secrets, environment variables, container directories, and `/opt/ai-review/defaults.yaml`—by the same setup scripts; apply any change with `--upgrade`.

#### Tier 3 secrets

| Name | Required | Value |
|---|---|---|
| `GITLAB_API_TOKEN` | yes | Bot user's `api`-scoped token |
| `AI_REVIEW_SIGNING_KEY` | yes | At least 32 characters, generated at install if unset. Signs the marks the service writes into GitLab (who asked for a review, the brief it answered), so nobody can forge them. Keep it: a new key no longer verifies earlier marks |

They are read from the secret store that `secrets.provider` in `defaults.yaml` names, as in Tier 2. Tier 3 has no `GITLAB_WEBHOOK_SECRET`, `GITLAB_READ_TOKEN` or model key, and holds no secret for the developers' sign-in.

#### Tier 3 environment variables

| Variable | Required | Value | Default |
|---|---|---|---|
| `GITLAB_URL` | yes | Your GitLab's address as the service reaches it | — |
| `AI_REVIEW_DEFAULTS_FILE` | yes | Path of `defaults.yaml` inside the container (`/config/defaults.yaml` in the bundles) | — |
| `FORWARDED_ALLOW_IPS` | no | The addresses whose `X-Forwarded-Proto` and `X-Forwarded-For` the service believes, `*` for any: your TLS proxy's. The bundles set `*` | `127.0.0.1,::1` |
| `AI_REVIEW_DATA_DIR` | no | Persistent data volume path | `/data` |
| `LOG_LEVEL` | no | `DEBUG`, `INFO`, `WARNING` or `ERROR` | `INFO` |
| `PORT` | no | Listening port inside the container | `8080` |

The service accepts only HTTPS: a request that came over plain HTTP, by the proxy's word or directly, gets `403 https-required`. Only the health probes `/healthz` and `/readyz` answer over plain HTTP. (`AI_REVIEW_ALLOW_PLAIN_HTTP=1` accepts plain HTTP from anywhere; it is for tests and never for an installation.)

Tier 3 uses `/data` (a version number for each MR it published to) and `/tmp`; `/work` stays empty.

#### The Tier 3 settings file

The setup script writes `/opt/ai-review/defaults.yaml` from the image's Tier 3 template. A file with `local_reviews` is a Tier 3 file; it may not have `model`. Every setting must be present.

| Setting | Template value | Meaning |
|---|---|---|
| `local_reviews.min_access_level` | `30` | The lowest role in the project that may get a brief and publish: `30` Developer, `40` Maintainer, `50` Owner. The MR's own author, with that role, may publish too |
| `local_reviews.lease_timeout_seconds` | `30` | A publish that holds an MR longer than this without a sign of life has stopped (its service was restarted), and the next publish takes over |
| `local_reviews.per_person_per_hour` | `10` | Requests of one person in one hour; more get `429` |
| `local_reviews.mcp.gitlab_client_id` | written by the setup script | The ID of the GitLab OAuth application the script created. Not a secret; do not change it |
| `local_reviews.mcp.gitlab_public_url` | not set | GitLab's address as the developers reach it—GitLab's `external_url`, without a path. Needed only when the service reaches GitLab at another address (`GITLAB_URL`): an internal name or IP address, a cluster service name, or a container on GitLab's own machine. Not set: the agents sign in at `GITLAB_URL`, which then must be the developers' address too |
| `local_reviews.mcp.min_skill_version` | `2` | An agent pack older than this is told to update. Version 2 is the first whose findings say whether they are about a secret: an installation upgraded from an earlier 1.1.0 build keeps `1` in its `defaults.yaml`; set `2` and write the agent packs again (`--agent-pack`) |
| `local_reviews.mcp.callback_ports` | `[33419, 33420, 33421]` | The sign-in's callback port, then spares, for Claude Code, Gemini CLI and Kiro. After a change, `--upgrade` creates the GitLab OAuth application again; then write the agent packs again |

The other settings of the file:

| Setting | Template value | Meaning |
|---|---|---|
| `projects.enabled_by_default` | `false` | `false`: a project is reviewed once its `ai-review-rules.yaml` sets `enabled: true`. `true`: every project is reviewed unless it sets `enabled: false` |
| `review.severity_threshold` | `high` | Every finding at or above it gets a thread; lower findings are listed in the summary note only |
| `review.focus` | `[security, correctness, api-compatibility]` | What the developer's agent looks at first |
| `ignore` | `["**/*.lock", "**/generated/**"]` | Files never reviewed; a project's own list replaces it |
| `network.allowed_hosts` | `[]` | The host of the secret store, when `secrets.provider` is `vault` or `aws` |
| `secrets` | `provider: environment` | Where the service reads `GITLAB_API_TOKEN` and `AI_REVIEW_SIGNING_KEY`: `environment`, `kubernetes`, `vault` or `aws` |

The developer's agent reads the project's `ai-review-rules.yaml` in its own checkout and applies it over these defaults; the service never reads a project file. A Tier 3 file has only these settings: Tier 2's other `review` settings (`max_inline_comments`, `max_turns`, `investigations`, `questions`, …) and its `retention`, `budget`, `concurrency`, `review_process`, `triggers`, and `gate` are refused by name, because Tier 3 does not use them.

A project can keep Tier 3 reviews out of GitLab with `local_reviews: { publish: false }` in its `ai-review-rules.yaml`: the agent then writes the review into a local file only.

### Project settings: `ai-review-rules.yaml`

Place `ai-review-rules.yaml` in a project's repository root to customize review behavior. Both tiers load it from the MR's **target branch**, so an MR cannot weaken its own review. Every setting is optional and inherits the installation's default when omitted; only `triggers.forks` and `review.questions` are Tier 2-only. Validate edits locally with `ai-review config validate ai-review-rules.yaml`.

**Enabling a project**: Set `enabled: true` in `ai-review-rules.yaml` on the MR target branch (usually the default branch). In Tier 2 this flag is mandatory unless operators changed `projects.enabled_by_default` to `true`; without it, jobs pass with `AI review is not enabled for this project`. In Tier 1 the CI job enables the project on its own, and setting `enabled: true` is harmless.

Example `ai-review-rules.yaml`:

```yaml
version: 1

enabled: true                        # false: this file's project is not reviewed
external_processing: allowed         # forbidden: the code may not leave the company; never reviewed

review:
  severity_threshold: high

gate:
  mode: blocking
  fail_on: high

components:                          # for repositories that hold several parts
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
  - Formatting and import order: the linter checks those.
```

#### Every project setting

| Setting | Values | Default | Meaning |
|---|---|---|---|
| `version` | `1` | `1` | Format version |
| `enabled` | `true`, `false` | Tier 1: `true`. Tier 2: `projects.enabled_by_default` | Whether the project is reviewed |
| `external_processing` | `allowed`, `forbidden` | `allowed` | `forbidden`: code may not leave the company; never reviewed |
| `triggers.forks` | `on_request`, `auto`, `off` | `on_request` | MRs from forks, Tier 2 only. `on_request`: a member comments `/ai-review`. `auto`: every pipeline. Fork reviews never block |
| `review.severity_threshold` | `critical`, `high`, `medium`, `low` | `high` | Findings below it are listed in the summary note only, without a thread |
| `review.max_inline_comments` | whole number, 0 or more | `15` | Threads per review for findings that do not block; more are listed in the summary note |
| `review.focus` | list of words | `[security, correctness, api-compatibility]` | What the reviewer looks at first |
| `review.max_turns` | whole number above 0 | `12` | How many times the reviewer may read more code before it must give its findings |
| `review.max_file_diff_lines` | whole number above 0 | `1500` | A file with a longer change is first shown to the model as a summary; the model reads its parts as needed |
| `review.max_review_diff_tokens` | `auto` or a whole number above 0 | `auto` | How much of the change is shown to the model at once. `auto`: half of the model's context window. A larger change is reviewed riskiest part first, and may end partial |
| `review.investigations.max_per_review` | whole number, 0 or more | `8` | Follow-up checks one review may start to confirm a suspected problem in the code. `0`: none |
| `review.investigations.parallel` | whole number above 0 | `3` | Follow-up checks at the same time. Lower it if the provider limits your rate |
| `review.investigations.max_turns` | whole number above 0 | `8` | How much code one follow-up check, or one answer to `/ai-review ask`, may read |
| `review.verify.max_items_per_call` | whole number above 0 | `10` | Findings double-checked in one model call |
| `review.verify.max_tokens_per_call` | whole number above 0 | `20000` | Size of one double-checking call |
| `review.scope.max_expansions` | whole number, 0 or more | `5` | How many times a review may read code of components the MR does not touch |
| `review.questions.max_question_chars` | 1 to 1000000 | `2000` | The longest question `/ai-review ask` accepts |
| `review.questions.max_answer_chars` | 1 to 1000000 | `8000` | The longest answer posted; a longer one is cut |
| `review.questions.max_conversation_chars` | 1 to 1000000 | `60000` | How much of the MR's discussion is sent with a question; the parts nearest the question are kept |
| `review.questions.max_note_chars` | 1 to 1000000 | `4000` | The longest single comment sent with a question; a longer one is cut |
| `gate.mode` | `blocking`, `advisory` | `blocking` | `advisory`: findings are posted but never fail the pipeline |
| `gate.fail_on` | `critical`, `high`, `medium` | `high` | The lowest severity that blocks |
| `components` | list | — | Parts of the repository and their dependencies so the reviewer checks impacted parts. Each item has `name` (unique single word), paths (≥ 1 file pattern), and `depends_on` (names of parts it uses) |
| `instructions` | text, at most 20000 characters | — | Plain-language team rules enforced during review, verification, and reply judgment. Assign each rule a short ID (e.g., `SEC-1`) so findings display it instead of a generic category |
| `ignore` | list of file patterns | `["**/*.lock", "**/generated/**"]` | Files never reviewed. The project's list replaces the installation's |

File patterns use * within a single folder segment and ** across any number of nested folders, for example
`services/**/*.py`.

#### Common tasks
**For project teams:**

| Task | How |
|---|---|
| Never fail the pipeline, only comment | `gate.mode: advisory` |
| Block on `critical` findings only | `gate.fail_on: critical` |
| Stop AI reviews of your project now | `enabled: false` |
| The code must not leave the company | `external_processing: forbidden` |
| Add a team rule | A line in `instructions` |
| Skip one MR | The MR label `ai-review::skip`: its pipelines get no AI review job |
| Accept a finding (wrong, or a risk you accept) | Reply why in its thread, then rerun the pipeline ([The finding is wrong](README.md#c-disputing-a-finding-or-accepting-a-risk)) |
| Trigger a review now, without waiting for a pipeline | Rerun the pipeline's `ai-review` job, or comment `/ai-review` (Tier 2; it never blocks) |

For operators:

| Task | Tier 1 | Tier 2 |
|---|---|---|
| Use another model of the same provider | Change `AI_REVIEW_MODEL` | `model.model` in `/opt/ai-review/defaults.yaml`, then the setup script's `--upgrade` |
| Use another provider | Change `AI_REVIEW_MODEL_ADAPTER`, `AI_REVIEW_MODEL` and the provider's variables | Change `model` and `network.allowed_hosts` in `/opt/ai-review/defaults.yaml`, then `--upgrade` with the new key in `AI_REVIEW_MODEL_API_KEY` |
| Allow larger reviews | `AI_REVIEW_MAX_INPUT_TOKENS`. A review takes at most 30 minutes; a `timeout` of the AI review job below 33 minutes shortens it | `budget.per_review` |
| Limit the spending per day | The provider's spend limit | `budget.daily` |
| More reviews at the same time | The runner's `limit` | `concurrency.max_reviews`, with more memory for the container |
| The provider limits your rate | Lower `AI_REVIEW_MAX_CONCURRENCY`, or the runner's `limit` | Lower `model.max_concurrency_per_review` or `concurrency.max_reviews` |
| Rotate a secret | Change the CI/CD variable | Set the new value in its environment variable and run the setup script's `--upgrade` ([Secrets](#secrets)) |

## Building and deploying from the source with make

This section covers building the reviewer image and operating Tier 2 deployments using the source repository's Makefile targets (paths are relative to the repository root). The plain Docker and setup-script commands in [Installation](#installation) perform the exact same steps without Make.

### Repository layout

| Path | What it is |
|---|---|
| `Dockerfile` | Builds the reviewer image (target `runtime` is the production image)|
| `ai_review/ci_jobs.yml` | CI job definition printed by `ai-review ci-template` |
| `deploy/setup/` | The Tier 2 and Tier 3 setup scripts `setup-compose.sh`, `setup-k8s.sh`, `setup-aws.sh` (with `common.sh`, `webhooks.py`, and `verify.py`) |
| `deploy/compose/` | The Docker Compose bundle: `compose.yaml`, `Caddyfile.example` |
| `deploy/helm/ai-review/` | The Helm chart; `values.yaml` describes every value |
| `ai-review-rules.yaml` | Project rules used when reviewing the source repository's own MRs |
| `openapi.json` | Tier 2 REST API OpenAPI specification |
| `Makefile`, `.env.example` | Build/deploy targets and parameter template |
| `ci/image-ci.sh` | BuildKit image build and Trivy scan for the source repository's pipeline |

### Build and push the image with make

Prerequisites: Docker (on Windows, Docker inside a WSL distribution) and GNU make. From the root of the source repository:

1. Create the parameter file: `cp .env.example .env.local`.
2. In `.env.local`, set `IMAGE_NAME` and `IMAGE_TAG` (the image tag of the reviewer image), `IMAGE_REGISTRY`
   (where to push it), `TRIVY_IMAGE` (the scanner) and, on Windows, `WSL_DISTRO`. The table under
   [make targets](#make-targets) describes each one.
3. Log in to the registry: `docker login <your registry's host>`.
4. Build, scan and push:

   ```sh
   make image image-scan image-push
   ```

   `make image` builds `IMAGE_NAME:IMAGE_TAG` from the `Dockerfile`, target `runtime`. `make image-scan` stops
   with an error if the image has a HIGH or CRITICAL vulnerability that has a fix. `make image-push` pushes it as
   `IMAGE_REGISTRY/IMAGE_NAME:IMAGE_TAG`. For example:

   ```
   built ai-review:1.1.0
   pushed registry.example.com/platform/ai-review:1.1.0
   ```

That pushed name is the `<reviewer image>:<image tag>` the rest of this README uses. To build a different
image tag once, give it on the command line: `make image image-scan image-push IMAGE_TAG=<image tag>`.

### make targets

`make help` lists all targets. Parameters live in `.env.local` (Git-ignored, no secrets), with precedence **command line > .env.local > environment variables** (e.g., `make image IMAGE_TAG=dev`), stopping with an explicit error if any required parameter is missing. On Windows, Docker targets execute inside `WSL_DISTRO`, and paths in `.env.local` must be paths inside that WSL distribution

| Target | What it does |
|---|---|
| `image` | Builds the reviewer image `IMAGE_NAME:IMAGE_TAG` from a fresh base image, then prints `built <name>:<image tag>` |
| `image-scan` | Scans it with Trivy (`TRIVY_IMAGE`); fails on a HIGH or CRITICAL vulnerability that has a fix |
| `image-push` | Tags it as `IMAGE_REGISTRY/IMAGE_NAME:IMAGE_TAG` and pushes it (run `docker login` first), then prints `pushed <registry>/<name>:<image tag>` |
| `image-ci` | For the pipeline: builds with BuildKit without a Docker daemon into `image.tar`, and scans it into `trivy-report.json` |
| `service-install` | Tiers 2 and 3: `deploy/setup/setup-SETUP.sh --install --tier TIER --image <the deployed image> SETUP_ARGS` (`--tier` only when `TIER` is set) |
| `service-upgrade` | Tiers 2 and 3: the same with `--upgrade`: applies `/opt/ai-review/defaults.yaml`, the image, env and secrets; restarts. With `TIER` of the other tier, moves the installation to it |
| `service-uninstall` | Tiers 2 and 3: the same with `--uninstall`; the data and `/opt/ai-review/defaults.yaml` are kept |
| `service-verify` | Tiers 2 and 3: the same with `--verify`: checks that the service answers at its address, and in Tier 3 where the agents sign in |
| `agent-pack` | Tier 3: the same with `--agent-pack AGENT --project PACK_PROJECT PACK_ARGS`: writes the agent's pack into the project; `AGENT=list` names the agents |
| `openapi` | Writes `openapi.json` from the code |
| `sync`, `lint`, `format`, `test-unit`, `test-functional`, `test-integration`, `test-all` | Development: dependencies, checks and tests |

The parameters in `.env.local`:

| Parameter | Used by | Value |
|---|---|---|
| `WSL_DISTRO` | Docker targets, on Windows | The WSL distribution with Docker, e.g. `Ubuntu-22.04` |
| `IMAGE_NAME` | `image*`, deploying targets | The name of the reviewer image, e.g. `ai-review` |
| `IMAGE_TAG` | `image*`, deploying targets | The image tag of the reviewer image, e.g. `1.1.0` |
| `IMAGE_REGISTRY` | `image-push`, deploying targets | The registry path, e.g. `registry.example.com/platform`. Empty: the local image only |
| `TRIVY_IMAGE` | `image-scan`, `image-ci` | Trivy's image, e.g. `aquasec/trivy:0.77.0` |
| `DEPLOY_IMAGE` | deploying targets | The reviewer image to run, e.g. `registry.example.com/platform/ai-review:1.1.0`. Empty: `IMAGE_REGISTRY/IMAGE_NAME:IMAGE_TAG`, or the local image without a registry |
| `SETUP` | `service-*` | The platform: `compose`, `k8s` or `aws` |
| `SETUP_ARGS` | `service-install`, `service-upgrade` | The script's options besides `--image` and `--tier`, e.g. Tier 2: `--gitlab-url https://gitlab.example.com --adapter openai --model <model id>`; Tier 3: `--gitlab-url https://gitlab.example.com --oauth-group <group> --agents claude-code` |
| `TIER` | `service-install`, `service-upgrade` | `2` or `3`. Empty: the installed tier, `2` at a first install |
| `AGENT` | `agent-pack` | The coding agent, for example `claude-code`; `list` names them |
| `PACK_PROJECT` | `agent-pack` | Your project's folder, as a Linux path |
| `PACK_ARGS` | `agent-pack` | Optional: `--approval`, `--private-network` |

Secrets never pass through Make or `.env.local`; the setup scripts read them from shell environment variables or interactive prompts.

### The source repository's own pipeline

When the source code is hosted as a GitLab project, its `.gitlab-ci.yml` runs `make lint`, `make test-unit`, and `make image-ci` using CI/CD variables defined in `.gitlab-ci.yml` (overridable in CI/CD settings):

| Variable | Value in `.gitlab-ci.yml` |
|---|---|
| `IMAGE_NAME` | `ai-review` |
| `IMAGE_TAG` | `$CI_COMMIT_SHORT_SHA` |
| `TRIVY_IMAGE` | `aquasec/trivy:0.77.0` |
| `SELF_REVIEW_IMAGE` | (not set by default) |

The `product-image` job requires a runner with runner tag `image-build` allowed to run privileged containers (needed by BuildKit); all other jobs run on unprivileged runners.

Reviewing the source repository's own MRs: Its `.gitlab-ci.yml` carries the `ai-review` job, referencing `SELF_REVIEW_IMAGE`, **commented out**: the repository's own pipeline has no AI review job. To enable self-review:

1. Put a reviewer image into your registry (`make image image-push`).
2. In `.gitlab-ci.yml`, remove the `#` in front of each line of the `ai-review` job.
3. In **Settings → CI/CD → Variables**, add `SELF_REVIEW_IMAGE`: that image with its image tag,
   `<reviewer image>:<image tag>`. The job runs only while this variable is set.
4. Configure the Tier 1 CI/CD variables (Tier 1, Step 4) and register an `ai-review` runner (Tier 1, Step 3); the root `ai-review-rules.yaml` controls self-review rules.

Delete `SELF_REVIEW_IMAGE`, or comment the job out again, to disable self-review.
