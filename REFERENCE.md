# AI Code Review for GitLab: command and API reference

This document is part of the [AI Code Review for GitLab](README.md) documentation.

**Contents**

- [Command reference](#command-reference)
  - [The setup scripts (Tier 2)](#the-setup-scripts-tier-2)
  - [The `ai-review` command](#the-ai-review-command)
- [API reference (Tier 2)](#api-reference-tier-2)

## Command reference

### The setup scripts (Tier 2)

Install, reconfigure, upgrade, and uninstall the Tier 2 Review Service through its platform setup script, which validates changes before applying them and stores non-secret options in `/opt/ai-review/setup.env`.

| Script | Platform | Run it |
|---|---|---|
| `setup-compose.sh` | One machine with Docker Compose | On that machine |
| `setup-k8s.sh` | Kubernetes with Helm | Where `kubectl` and `helm` reach the cluster |
| `setup-aws.sh` | Amazon EKS | Where `kubectl`, `helm` and the `aws` CLI reach the cluster and the account |

**Actions (same across all three scripts):**

| Action | What it does |
|---|---|
| `--install` | Creates `/opt/ai-review`, writes and checks `defaults.yaml`, stores the secrets, starts the service, waits until it is ready and checks every secret, creates the webhooks (`--webhook-group`), and remembers the options in `/opt/ai-review/setup.env` |
| `--upgrade` | Checks `/opt/ai-review/defaults.yaml`, applies it with any new image, environment variable, secret or option, and restarts the service. Creates the webhooks of projects added since, and gives every webhook the current secret. Changes nothing when the file has a problem |
| `--uninstall` | Deletes the webhooks it made, stops and removes the service and its secrets. Keeps `/opt/ai-review/defaults.yaml` and the data volume, and prints how to delete them |
| `--help` | Lists every option |

**Options.** `--upgrade` keeps what `--install` was given unless you give it again:

| Option | Scripts | Value |
|---|---|---|
| `--image <ref>` | all | The reviewer image, pinned by digest: `<reviewer image>@sha256:<digest>`. Required by `--install` |
| `--gitlab-url <url>` | all | Where the service reaches GitLab. Required by `--install` |
| `--adapter`, `--model`, `--verifier-model`, `--region`, `--endpoint-host`, `--context-window` | all | Write a new `defaults.yaml` (`--install` only; it asks before replacing an existing file) ([step 5](INSTALL.md#tier-2-step-5-run-the-setup-script)) |
| `--env NAME=value` | all | A plain environment variable of the service; repeat for more |
| `--service-url <url>` | all | The service's address for GitLab and the CI jobs, for the webhooks. Required: asked by `--install` when not given. Kubernetes: default `https://<host>` |
| `--webhook-group <group>` | all | Create the comment webhooks in the projects of this group and its subgroups (needs `GITLAB_MAINTAINER_TOKEN`). Asked by `--install` when not given; empty: no webhooks |
| `--port <n>` | compose | The machine's port. Default `8080` |
| `--listen <address>` | compose | The machine's address the service listens on. Default `127.0.0.1`: only a local reverse proxy reaches it |
| `--host <name>` | k8s, aws | The service's host name for the ingress. Required by `--install` |
| `--tls-secret <name>` | k8s, aws | A TLS Secret for that host (or let cert-manager make one) |
| `--ingress-class <name>` | k8s, aws | The ingress class, e.g. `nginx`. AWS default `alb` |
| `--values <file>` | k8s, aws | Your own values file on top of the chart's, e.g. the network policy's addresses |
| `--namespace <name>`, `--release <name>` | k8s, aws | Default `ai-review` both |
| `--aws-region <region>` | aws | The region of the secret. Required by `--install` |
| `--secret-id <name>` | aws | The secret's name in AWS Secrets Manager. Default `ai-review/production` |
| `--role-arn <arn>` | aws | The pod's IAM role (IRSA) |
| `--storage-class <name>` | aws | Default `gp3` |

Secrets come strictly from environment variables (`GITLAB_API_TOKEN`, `AI_REVIEW_MODEL_API_KEY`, `GITLAB_READ_TOKEN`, `GITLAB_WEBHOOK_SECRET`, `GITLAB_MAINTAINER_TOKEN`), with `--install` prompting for any unset required secret and `--upgrade` updating a secret only when exported. Scripts exit 0 on success and 2 on failure.

Everyday operator tasks (use `setup-k8s.sh` or `setup-aws.sh` equivalently on Kubernetes/EKS):

| Task | How |
|---|---|
| Change a setting | Edit `/opt/ai-review/defaults.yaml`, then `./setup-compose.sh --upgrade` |
| Install a new version | Build it ([Build the reviewer image](INSTALL.md#build-the-reviewer-image)), then `./setup-compose.sh --upgrade --image <reviewer image>@sha256:<new digest>`; change your projects' AI review job to the same version |
| Rotate a secret | `GITLAB_API_TOKEN=<new token> ./setup-compose.sh --upgrade` |
| Add an environment variable | `./setup-compose.sh --upgrade --env NAME=value` |
| Webhooks for new projects | `GITLAB_MAINTAINER_TOKEN=<your token> ./setup-compose.sh --upgrade` |
| Is it up? | `curl -fsS https://<the service's host name>/readyz` |
| Its log | `cd /opt/ai-review && docker compose logs -f ai-review`, or `kubectl -n ai-review logs -f deploy/ai-review` |
| Remove it | `./setup-compose.sh --uninstall` |

### The `ai-review` command

The reviewer image includes the ai-review binary with no default entrypoint, so every container invocation starts with ai-review (--help lists options for any subcommand). Run it anywhere with Docker (`docker run --rm <reviewer image>:<image tag> ai-review <command>`) or inside a running Tier 2 service where settings and secrets are already loaded (`cd /opt/ai-review && docker compose exec ai-review ai-review <command>` or `kubectl -n ai-review exec deploy/ai-review -- ai-review <command>`).

| Command | What it does |
|---|---|
| `ai-review ci-template [--image <reviewer image>:<image tag>]` | Prints the AI review job for your project's `.gitlab-ci.yml`, with the image filled in |
| `ai-review deploy-files --output <folder>` | Tier 2: writes the setup scripts (`setup/`), the Docker Compose bundle (`compose/`) and the Helm chart (`helm/ai-review/`) into a new or empty folder |
| `ai-review ci` | What the AI review job runs. Reviews in the job (Tier 1), or asks the service when `AI_REVIEW_SERVICE_URL` is set (Tier 2) |
| `ai-review run` | Tier 1: reviews an MR. In a CI job every option has its default from GitLab's variables. Options: `--project <id or path>`, `--mr <number>`, `--sha <commit>`, `--dry-run` (print the review instead of posting it), `--job-timeout <seconds>`, `--pipeline <id>` (whose Secret Detection and other analyser reports to read) |
| `ai-review submit` | Tier 2: asks the service for the gate check of the pipeline. Options: `--project`, `--mr`, `--sha`, `--wait`, `--job-timeout` |
| `ai-review config validate <file> [--kind defaults\|project]` | Checks a settings file or a project settings file without contacting anything |
| `ai-review config init` | Writes the Tier 2 settings file; the setup scripts use it (see [Write the file](INSTALL.md#generate-the-file)) |
| `ai-review config show` | Prints the settings a review gets. Settings come from `--defaults <file>` or `AI_REVIEW_DEFAULTS_FILE` (Tier 2), else from the Tier 1 variables. Add a project with `--project-file <file>`, or read an MR from GitLab with `--project <path> --mr <number>` (needs `GITLAB_URL` and `GITLAB_API_TOKEN`). `--full` shows the effect of `/ai-review full`. In the running service (with `secrets.provider: environment`) it has all of these |
| `ai-review serve` | Tier 2: runs the service. It refuses to start outside a hardened container |
| `ai-review secrets check` | Tier 2: loads every secret the service needs and prints each name with `ok` or its problem. Run it in the running service |

**Exit codes:** 0 passed or done, 1 blocked (or invalid config file), 2 environment, network, or reviewer error.

## API reference (Tier 2)

The Review Service REST API is mounted under `/v1`, described in openapi.json in this repository and served live at `/v1/openapi.json`. `/healthz` answers while the service is running, and `/readyz` responds once it is ready to work. Errors are returned as problem details (`application/problem+json`).

| Method | Path | What it does | Who may call it |
|---|---|---|---|
| POST | `/v1/projects/{project_id}/merge-requests/{mr_iid}/gate-checks` | A pipeline's review: pass, block, or review first | A CI job, with its ID token |
| GET | `/v1/gate-checks/{check_id}` | The outcome of a gate check; `?wait=` waits up to 60 seconds | The CI job of that MR |
| GET | `/v1/projects/{project_id}/merge-requests/{mr_iid}/gate` | The MR's gate | The CI job of that MR |
| GET | `/v1/reviews/{review_id}` | One review; `?wait=` waits up to 60 seconds | The CI job of that MR |
| POST | `/v1/gitlab-events` | GitLab's webhook for comments | GitLab, with the webhook secret |

The service intentionally exposes no administrator API; all installation, configuration, and rotation changes go through the setup scripts.
