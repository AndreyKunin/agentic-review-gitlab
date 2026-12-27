# AI Code Review for GitLab: command and API reference

This document is part of the [AI Code Review for GitLab](README.md) documentation.

**Contents**

- [Command reference](#command-reference)
  - [The setup scripts (Tiers 2 and 3)](#the-setup-scripts-tiers-2-and-3)
  - [The `ai-review` command](#the-ai-review-command)
- [API reference (Tier 2)](#api-reference-tier-2)
- [MCP reference (Tier 3)](#mcp-reference-tier-3)

## Command reference

### The setup scripts (Tiers 2 and 3)

Install, reconfigure, upgrade, and uninstall the Review Service through its platform setup script, which validates changes before applying them and stores non-secret options in `/opt/ai-review/setup.env`. The same scripts install Tier 2 and Tier 3, and move an installation between them.

| Script | Platform | Run it |
|---|---|---|
| `setup-compose.sh` | One machine with Docker Compose | On that machine |
| `setup-k8s.sh` | Kubernetes with Helm | Where `kubectl` and `helm` reach the cluster |
| `setup-aws.sh` | Amazon EKS | Where `kubectl`, `helm` and the `aws` CLI reach the cluster and the account |

**Actions (same across all three scripts):**

| Action | What it does |
|---|---|
| `--install` | Creates `/opt/ai-review`, writes and checks the tier's `defaults.yaml`, stores the secrets, starts the service, waits until it is ready and checks every secret, creates the webhooks (Tier 2, `--webhook-group`) or the group's GitLab OAuth application (Tier 3, `--oauth-group`, `--agents`), and remembers the options in `/opt/ai-review/setup.env`. Tier 2 unless `--tier 3`; it refuses to change the tier of an existing installation |
| `--upgrade` | Checks `/opt/ai-review/defaults.yaml`, applies it with any new image, environment variable, secret or option, and restarts the service. Tier 2: creates the webhooks of projects added since, and gives every webhook the current secret. Changes nothing when the file has a problem. With `--tier` of the other tier, it moves the installation: it keeps the old settings as `defaults.yaml.bak`, writes a new `defaults.yaml`, and removes the old tier's secrets, Tier 2's webhooks or Tier 3's OAuth application. Tier 3: creates the OAuth application again when its sign-in addresses changed (other `--agents`, other `local_reviews.mcp.callback_ports`), and writes its new ID into `defaults.yaml` |
| `--verify` | Checks the service at `--service-url`, the way GitLab, the CI jobs and the agents reach it: `/readyz` answers ready, and in Tier 3 the sign-in metadata names the service's `/mcp` and GitLab as the developers reach it. Prints what it checked, or what is wrong |
| `--agent-pack <agent>` | Tier 3: writes the agent's pack into the project folder `--project`, with the installation's service address and Application ID, and prints each file. A file is replaced only if the script wrote it and nobody changed it since (`.ai-review/agent-packs.json`). Only the installation's `--agents`. `--agent-pack list` prints them, one per line: the value to give `--agent-pack`, then the agent's name |
| `--uninstall` | Deletes the webhooks or the OAuth application it made, stops and removes the service and its secrets. Keeps `/opt/ai-review/defaults.yaml` and the data volume, and prints how to delete them |
| `--help` | Lists every option |

**Options.** `--upgrade` keeps what `--install` was given unless you give it again:

| Option | Scripts | Value |
|---|---|---|
| `--tier 2` or `--tier 3` | all | The tier. Default: the installed one; `2` at a first install |
| `--image <ref>` | all | The reviewer image and its image tag: `<reviewer image>:<image tag>`. The script pulls it from the registry and runs it pinned by its digest (Docker Compose: an image only on this machine runs by its tag). Required by `--install` |
| `--gitlab-url <url>` | all | Where the service reaches GitLab. Required by `--install` |
| `--adapter`, `--model`, `--verifier-model`, `--region`, `--endpoint-host`, `--context-window` | all | Tier 2: write a new `defaults.yaml` (`--install`, where it asks before replacing an existing file, or a move to Tier 2) ([step 5](INSTALL.md#tier-2-step-5-run-the-setup-script)) |
| `--oauth-group <group>` | all | Tier 3: the GitLab group, by its path, that owns the OAuth application developers sign in with. The script creates the application there with `GITLAB_OWNER_TOKEN`. Asked when not given |
| `--agents <agent>,…` | all | Tier 3: the coding agents your developers use: `claude-code`, `openai-codex`, `copilot`, `cursor`, `gemini-cli`, `kiro`, `devin`, `junie`, `opencode`, `kilo-code`, `cline`, `goose`. Listed and asked when not given |
| `--env NAME=value` | all | A plain environment variable of the service; repeat for more |
| `--project <folder>` | all | `--agent-pack`: your project's folder |
| `--approval` | all | `--agent-pack`: the agent may call `ai_review_brief`, which only reads, without asking, where it allows that in a project file |
| `--private-network` | all | `--agent-pack`, Gemini CLI only: sign-in with a GitLab on a private address |
| `--service-url <url>` | all | The service's address for GitLab, the CI jobs and the developers' agents. Required: asked by `--install` when not given. Kubernetes: default `https://<host>` |
| `--webhook-group <group>` | all | Tier 2: create the comment webhooks in the projects of this group and its subgroups (needs `GITLAB_MAINTAINER_TOKEN`). Asked by a Tier 2 `--install` when not given; empty: no webhooks. Refused in Tier 3 |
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

Secrets come strictly from environment variables (both tiers: `GITLAB_API_TOKEN`; Tier 2: `AI_REVIEW_MODEL_API_KEY`, `GITLAB_READ_TOKEN`, `GITLAB_WEBHOOK_SECRET`, `GITLAB_MAINTAINER_TOKEN`; Tier 3: `AI_REVIEW_SIGNING_KEY`, and `GITLAB_OWNER_TOKEN`, a group Owner's own token for the OAuth application, never stored), with `--install` (or a move to the tier) prompting for any unset required secret and generating `GITLAB_WEBHOOK_SECRET` and `AI_REVIEW_SIGNING_KEY` when unset (a stored signing key is kept), and `--upgrade` updating a secret only when exported. Every run ends with one line: `done: …` when the action finished (exit 0), or `stopped: --<action> did not finish (the error is above)` when it did not (exit 2, or the failing command's code).

Everyday operator tasks (use `setup-k8s.sh` or `setup-aws.sh` equivalently on Kubernetes/EKS):

| Task | How |
|---|---|
| Change a setting | Edit `/opt/ai-review/defaults.yaml`, then `./setup-compose.sh --upgrade` |
| Install a new version | Build it ([Build the reviewer image](INSTALL.md#build-the-reviewer-image)), then `./setup-compose.sh --upgrade --image <reviewer image>:<new image tag>`; change your projects' AI review job to the same version |
| Rotate a secret | `GITLAB_API_TOKEN=<new token> ./setup-compose.sh --upgrade` |
| Add an environment variable | `./setup-compose.sh --upgrade --env NAME=value` |
| Webhooks for new projects (Tier 2) | `GITLAB_MAINTAINER_TOKEN=<your token> ./setup-compose.sh --upgrade` |
| Move to Tier 3 | `./setup-compose.sh --upgrade --tier 3 --oauth-group <group> --agents claude-code` |
| Move to Tier 2 | `./setup-compose.sh --upgrade --tier 2 --adapter <adapter> --model <model id> --webhook-group <group>` |
| Agent pack (Tier 3) | `./setup-compose.sh --agent-pack <agent> --project <your project's folder>` |
| Is it up? | `./setup-compose.sh --verify` |
| Its log | `cd /opt/ai-review && docker compose logs -f ai-review`, or `kubectl -n ai-review logs -f deploy/ai-review` |
| Remove it | `./setup-compose.sh --uninstall` |

### The `ai-review` command

The reviewer image includes the ai-review binary with no default entrypoint, so every container invocation starts with ai-review (--help lists options for any subcommand). Run it anywhere with Docker (`docker run --rm <reviewer image>:<image tag> ai-review <command>`) or inside a running Tier 2 service where settings and secrets are already loaded (`cd /opt/ai-review && docker compose exec ai-review ai-review <command>` or `kubectl -n ai-review exec deploy/ai-review -- ai-review <command>`).

| Command | What it does |
|---|---|
| `ai-review ci-template [--image <reviewer image>:<image tag>]` | Prints the AI review job for your project's `.gitlab-ci.yml`, with the image filled in |
| `ai-review deploy-files --output <folder>` | Tiers 2 and 3: writes the setup scripts (`setup/`), the Docker Compose bundle (`compose/`) and the Helm chart (`helm/ai-review/`) into a new or empty folder |
| `ai-review ci` | What the AI review job runs. Reviews in the job (Tier 1), or asks the service when `AI_REVIEW_SERVICE_URL` is set (Tier 2) |
| `ai-review run` | Tier 1: reviews an MR. In a CI job every option has its default from GitLab's variables. Options: `--project <id or path>`, `--mr <number>`, `--sha <commit>`, `--dry-run` (print the review instead of posting it), `--job-timeout <seconds>`, `--pipeline <id>` (whose Secret Detection and other analyser reports to read) |
| `ai-review submit` | Tier 2: asks the service for the gate check of the pipeline. Options: `--project`, `--mr`, `--sha`, `--wait`, `--job-timeout` |
| `ai-review config validate <file> [--kind defaults\|project]` | Checks a settings file or a project settings file without contacting anything |
| `ai-review config init` | Writes the Tier 2 settings file (`--adapter`, `--model`, …), or the Tier 3 one (`--gitlab-client-id <client id>`, which the setup scripts fill in); the setup scripts use it (see [Write the file](INSTALL.md#generate-the-file)) |
| `ai-review config show` | Prints the settings a review gets. Settings come from `--defaults <file>` or `AI_REVIEW_DEFAULTS_FILE` (Tier 2), else from the Tier 1 variables. Add a project with `--project-file <file>`, or read an MR from GitLab with `--project <path> --mr <number>` (needs `GITLAB_URL` and `GITLAB_API_TOKEN`). `--full` shows the effect of `/ai-review full`. In the running service (with `secrets.provider: environment`) it has all of these |
| `ai-review serve` | Tiers 2 and 3: runs the service of the tier its `defaults.yaml` sets. It refuses to start outside a hardened container |
| `ai-review secrets check` | Tiers 2 and 3: loads every secret the service needs and prints each name with `ok` or its problem. Run it in the running service |
| `ai-review agent-pack list` | Tier 3: the coding agents, whether each is supported, and the files each pack writes |
| `ai-review agent-pack write --agent <agent> --output <project folder> --service-url <url> [--defaults <file>] [--approval] [--private-network]` | Tier 3: writes the agent's pack into your project and prints each file. `--defaults` (or `AI_REVIEW_DEFAULTS_FILE`) is the Tier 3 `defaults.yaml`. A file is replaced only if this command wrote it and nobody changed it since (`.ai-review/agent-packs.json`). `--approval`: the agent may call `ai_review_brief` without asking, where it allows that in a project file. `--private-network`: Gemini CLI only, for a GitLab on a private address |
| `ai-review agent-pack redirect-uris [--agent <agent> …] [--defaults <file>] [--service-url <url>]` | Tier 3: prints the callback addresses the GitLab OAuth application must list, one per line; for every agent when none is given. `--service-url` is needed for OpenAI Codex |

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

## MCP reference (Tier 3)

A Tier 3 service offers one remote MCP server, at `https://<the service host name>/mcp` (Streamable HTTP). Only the `ai-review` instructions of an agent pack use it; it does not start reviews by itself and is no general review tool. Every request needs a GitLab OAuth token of the installation's application with exactly the scope `read_user`, sent by the agent's app as `Authorization: Bearer`. Without one, the answer is `401` with a `WWW-Authenticate` header that points to `/.well-known/oauth-protected-resource/mcp`, which names your GitLab as the place to sign in.

| Kind | Name | What it does | Who may use it |
|---|---|---|---|
| Tool | `ai_review_brief(project, mr, skill_version)` | The MR's brief: its commits, the last reviewed commit, the installation's defaults, the open findings, the threads to judge, the review instructions, whether the result may be published, and the version and signed fingerprint the submit must send back. Only reads | A signed-in person with the installation's minimum role in the project |
| Tool | `ai_review_submit(project, mr, version, fingerprint, fingerprint_hmac, head_sha, result, skill_version, agent, model)` | Publishes one review, all changes at once: new findings, rechecks of open findings, judgments of replies. Posts with the bot user | The same, checked again |
| Resource | `ai-review://schema/result` | The JSON schema of `result` | Any signed-in person |
| Resource | `ai-review://instructions` | The review instructions | Any signed-in person |
| Prompt | `ai-review` | The same instructions, for apps that show a server's prompts | Any signed-in person |

`project` is the project's id or its path. Plain HTTP is refused with `403 https-required`.

The sign-in is checked before any tool runs, and its refusals are HTTP answers: `401 invalid-token` (no token, or one of another application, with other scopes, expired or revoked; a personal access token too) and `403 account-refused` (a bot user, or a blocked one). A tool's refusal is a tool error whose text is a JSON object: `status`, `name`, `detail`, and with some `problems` (every problem of a result) or `version` (the MR's version after a broken-off publish).

| Status | Name | Meaning |
|---|---|---|
| `403` | `access-denied` | Not a member of the project, or too low a role |
| `403` | `fork` | The MR comes from a fork: Tier 3 does not review those |
| `404` | `mr-not-found` | The MR does not exist, or the person cannot see it |
| `409` | `version-conflict` | The MR's review changed since the brief (a publish, a reply, a resolved thread): review again |
| `409` | `head-moved` | The MR has new commits since the brief: review again |
| `409` | `mr-closed` | The MR was merged or closed meanwhile: nothing was published |
| `409` | `mr-not-ready` | GitLab is still preparing the MR's diff: ask again in a moment |
| `413` | | A request larger than 1 MiB (refused by the MCP server itself) |
| `422` | `invalid-result` | The result is invalid; `problems` lists every problem |
| `422` | `brief-mismatch` | The version, fingerprint or signature is not the brief's: get a new brief |
| `426` | `skill-too-old` | The `ai-review` instructions are older than `local_reviews.mcp.min_skill_version`: update the agent pack |
| `429` | `too-many-requests` | Too many requests of one person in one hour (`local_reviews.per_person_per_hour`) |
| `502` | `partly-applied` | GitLab broke off a publish; the MR's version changed (`version`): review again |
| `503` | `gitlab-unavailable` | GitLab was unavailable before anything was written: the same result may be sent again |
