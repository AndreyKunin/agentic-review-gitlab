# AI Code Review for GitLab

AI Code Review gives every merge request (MR) a first review by an AI model. The review appears in the MR the
way a colleague's would: a comment thread on each problem found, and one summary comment. It looks only at what
the MR changes. It runs as a job in the MR's pipeline, and a serious problem fails that pipeline until someone
fixes it, or explains in its thread why it needs no fix and resolves the thread.

Each team decides in a small file in its own repository whether the reviewer runs, how strict it is, and which
team rules it applies. The reviewer works with Anthropic, OpenAI, Google Gemini, AWS Bedrock, Azure OpenAI,
Google Vertex AI or your own OpenAI-compatible model server (for example vLLM). Always use a company account
with the provider (see [Licensing](#licensing)).

**Contents**

- [What the reviewer is](#what-the-reviewer-is)
- [Installation](#installation)
  - [Install Tier 1](#install-tier-1)
  - [Install Tier 2](#install-tier-2)
  - [Upgrade from Tier 1 to Tier 2](#upgrade-from-tier-1-to-tier-2)
  - [Upgrade the reviewer, back up, uninstall](#upgrade-the-reviewer-back-up-uninstall)
- [Configuration](#configuration)
  - [Tier 1: CI/CD variables](#tier-1-cicd-variables)
  - [Tier 2: the service](#tier-2-the-service)
  - [Project settings: `ai-review-rules.yaml`](#project-settings-ai-review-rulesyaml)
- [Using it in a merge request](#using-it-in-a-merge-request)
- [When something goes wrong](#when-something-goes-wrong)
- [Command reference](#command-reference)
- [API reference (Tier 2)](#api-reference-tier-2)
- [Security, sizing and network](#security-sizing-and-network)
- [Building the reviewer image](#building-the-reviewer-image)
- [Licensing](#licensing)
- Changes in each version: [CHANGELOG.md](CHANGELOG.md)

## What the reviewer is

The reviewer is a program in a Docker image, **the reviewer image**. A job in your project's MR pipeline runs
it. It reads what the MR changes, asks an AI model to review it, double-checks every problem the model reports,
and posts the confirmed ones to the MR as comment threads of a GitLab user made for it, the **bot user**. If an
important problem is open, the job fails the pipeline.

The words used in this document:

| Term | Meaning |
|---|---|
| **Bot user** | A GitLab user created only for the reviewer. Its comments are the review. |
| **Finding** | One problem the reviewer found, with a **severity**: `critical`, `high`, `medium` or `low`. |
| **Thread** | The comment thread the reviewer opens on the changed line of a finding. |
| **Summary note** | One comment per MR that lists the open findings and the review's outcome. The reviewer updates it on every review, and deletes it when nothing is open. |
| **Gate** | The reviewer's verdict on the pipeline. **Blocked**: an important finding is still open, so the review job fails the pipeline. **Clear**: nothing is in the way. |
| **Blocking finding** | A finding at or above the severity the project chose (default `high`) that is still open: not fixed, and not accepted ([Disputing a finding](#disputing-a-finding)). |
| **Adapter** | The part of the reviewer that talks to one kind of model provider. An installation uses exactly one adapter. |
| **The reviewer image** | The Docker image that contains the reviewer. The reviewer is delivered only as this image: nothing of the reviewer goes into your GitLab projects or their version control. Every review job and the service run it. |
| **Your project** | A project whose merge requests are reviewed. Its `.gitlab-ci.yml` gets the two AI review jobs. |
| **AI review jobs** | The two CI jobs your project's `.gitlab-ci.yml` gets: `ai-review` and `ai-review: review now`. They run the reviewer image. `ai-review ci-template` prints them. |
| **Review Service** | Tier 2 only: a service that runs the reviews for the CI jobs (see [The two tiers](#the-two-tiers)). |

**Tag** means two different things here, always named in full:

| Term | Meaning |
|---|---|
| **Image tag** | The tag of the reviewer image: the part after `:` in its name, for example `1.0.0` in `registry.example.com/platform/ai-review:1.0.0`. It says which version of the reviewer runs |
| **Runner tag** | A label of a GitLab runner. The review job runs only on runners with the runner tag `ai-review` |

In commands and examples, a word in angle brackets such as `<reviewer image>` or `<image tag>` is a value you
replace with your own; everything else is written as shown. Where an example value helps, it follows with "for
example".

### How a review works

When a pipeline runs for an MR, the review:

1. Reads the project's settings file `ai-review-rules.yaml` from the MR's target branch.
2. Reads the report of GitLab Secret Detection from the same pipeline. Any secret found there is blanked out
   before code is sent to the model, and reported as a critical finding.
3. Sends the change to the model. The model reads the surrounding code where it needs to, and every finding is
   checked a second time before it is posted.
4. Posts a thread per finding and, while any issue is open, a summary note; then passes or fails the job.

Every later pipeline of the same MR reviews the commits pushed since the last finished review, even after the
gate has passed: earlier commits are not reviewed again, new ones always are. A review that crashes, or is
cancelled before it posts its results, does not count, so the next review also covers its commits. Anyone can
ask for an extra review at any time (see [Using it in a merge request](#using-it-in-a-merge-request)).

### The two tiers

**Tier 1** runs only as a CI job on your GitLab runners; nothing else is installed. The job itself reviews the
MR: it holds the bot user's token and the model key, from CI/CD variables.

```mermaid
flowchart LR
  dev["Developer"] -->|"pushes to an MR"| gl["GitLab"]
  gl -->|"MR pipeline"| runner["GitLab runner<br/>runner tag ai-review"]
  runner -->|"runs the AI review job<br/>in the reviewer image"| job["Review job"]
  job -->|"reads the MR, its code and the Secret Detection report;<br/>posts threads and the summary note"| gl
  job -->|"the change to review"| model["Model provider"]
```

**Tier 2** adds the **Review Service**: one container with one volume, on Kubernetes or on one machine with
Docker Compose, behind HTTPS. The CI job no longer reviews; it asks the service, proving who it is with a
short-lived GitLab ID token, and waits for the answer. The bot user's token and the model key stay in the
service. The service also answers comment commands such as `/ai-review`, which GitLab sends it through a webhook.

```mermaid
flowchart LR
  dev["Developer"] -->|"pushes to an MR,<br/>comments /ai-review"| gl["GitLab"]
  gl -->|"MR pipeline"| runner["GitLab runner<br/>runner tag ai-review"]
  runner -->|"runs the AI review job<br/>in the reviewer image"| job["CI job"]
  job -->|"asks for the review:<br/>HTTPS with its ID token"| svc["Review Service<br/>reviewer image + volume"]
  gl -->|"webhook: comments"| svc
  svc -->|"reads the MR, its code and reports;<br/>posts threads and the summary note"| gl
  svc -->|"the change to review"| model["Model provider"]
  admin["Administrator<br/>ai-review admin"] -->|"settings, reports"| svc
```

| | Tier 1 | Tier 2 |
|---|---|---|
| What you run | Only GitLab runners | GitLab runners, and one container with one volume, behind HTTPS |
| Where the model key and bot token are | CI/CD variables (masked) of the group | Inside the service only. CI jobs prove who they are with short-lived GitLab ID tokens |
| Where the installation's settings are (model, limits) | CI/CD variables | The service's settings file, changed through the service's API without redeploying |
| Where a project's settings are (strictness, team rules) | `ai-review-rules.yaml` in the project | `ai-review-rules.yaml` in the project |
| Review in the pipeline, gate, threads, summary note | ✅ | ✅ |
| All model providers | ✅ | ✅ |
| Manual job "ai-review: review now" | ✅ | ✅ |
| Token and time limit per review | ✅ | ✅ |
| Daily token budget for all reviews | — (use the provider's spend limit) | ✅ |
| Comment commands `/ai-review …` and answers to questions | — | ✅ |
| Resume a failed review where it stopped | — (it starts again) | ✅ |
| MRs from forks | Not reviewed | Reviewed on request, never blocking |
| Good for | Trying it out, small teams | Use across the organisation |

Projects do not change when you move from Tier 1 to Tier 2 (see [Upgrade from Tier 1 to
Tier 2](#upgrade-from-tier-1-to-tier-2)).

### What configures what

**Tier 1.** Everything is in GitLab and on the runner.

```mermaid
flowchart LR
  subgraph group["GitLab group: CI/CD variables"]
    secrets["Secrets, masked, environment ai-review:<br/>GITLAB_API_TOKEN, GITLAB_READ_TOKEN,<br/>AI_REVIEW_MODEL_API_KEY, cloud credentials"]
    model["Model and limits:<br/>AI_REVIEW_MODEL_ADAPTER, AI_REVIEW_MODEL,<br/>AI_REVIEW_MODEL_*, AI_REVIEW_MAX_*"]
  end
  subgraph project["Your project's repository"]
    ci[".gitlab-ci.yml: the AI review jobs<br/>image tag, timeout, runner tags"]
    rules["ai-review-rules.yaml, target branch:<br/>on or off, strictness, team rules, ignored files"]
  end
  toml["Runner: config.toml<br/>runner tag, allowed image, sandbox, limit"]
  secrets --> job["Review job"]
  model --> job
  ci --> job
  rules --> job
  toml --> job
```

**Tier 2.** GitLab knows only where the service is; the service holds the secrets and the settings.

```mermaid
flowchart LR
  subgraph gitlab["GitLab"]
    url["Group CI/CD variable:<br/>AI_REVIEW_SERVICE_URL"]
    ci[".gitlab-ci.yml of your project:<br/>the AI review jobs"]
    rules["ai-review-rules.yaml of your project"]
    hook["Webhook of each project,<br/>with GITLAB_WEBHOOK_SECRET"]
  end
  subgraph service["Review Service"]
    secrets["Secrets: GITLAB_API_TOKEN, GITLAB_WEBHOOK_SECRET,<br/>GITLAB_READ_TOKEN, AI_REVIEW_MODEL_API_KEY<br/>from service.env, a Kubernetes Secret,<br/>Vault or AWS Secrets Manager"]
    env["Environment variables:<br/>GITLAB_URL, AI_REVIEW_ADMINS, …<br/>from service.env or Helm values"]
    file["Settings file defaults.yaml:<br/>model, budgets, project defaults, secret store;<br/>later changed with ai-review admin"]
  end
  toml["Runner: config.toml"]
  url --> job["CI job"]
  ci --> job
  toml --> job
  job --> svc["Review Service"]
  hook --> svc
  rules -->|"read for each MR"| svc
  secrets --> svc
  env --> svc
  file --> svc
```

## Installation

Install one tier. Tier 1 needs only GitLab and a runner; Tier 2 adds the service. Both start with the same
GitLab preparation, which each guide describes in full.

### Install Tier 1

#### 1. Check the requirements

- **GitLab 19.4 or later**, Free or any paid tier. The reviewer reads analyser reports through an API that
  GitLab added in 19.4.
- **An account with one model provider**, used through a company contract (see [Licensing](#licensing)).
- **GitLab runners** that can run Docker images (the Docker or Kubernetes executor). Privileged mode is not
  needed.
- **Outbound network** from the runners to GitLab and to the model provider's endpoint.

#### 2. Create the bot user and its token

1. Create a GitLab user for the reviewer, for example `ai-review-bot`. Its name appears on every review comment.
2. Give it the **Developer** role in the groups or projects to review. Developer is needed to read the
   pipeline's Secret Detection report.
3. Create a personal access token for it with the scope **`api`**. This token becomes the CI/CD variable
   `GITLAB_API_TOKEN`. The reviewer reads MRs and repository files with it, and posts, updates and resolves its
   own comments. It never touches other people's comments.
4. Optional: a second token of the same user with only the scope `read_repository`, as `GITLAB_READ_TOKEN`. The
   reviewer then uses it to clone the code, and the `api` token only for the API.

#### 3. Put the reviewer image in your registry

The reviewer is delivered as a Docker image, `<reviewer image>:<image tag>`. Put it into a registry your
runners can pull from:

```sh
docker pull <the image as you received it>
docker tag <the image as you received it> <reviewer image>:<image tag>
docker push <reviewer image>:<image tag>
```

- `<reviewer image>`: the image's name in your registry, for example `registry.example.com/platform/ai-review`.
- `<image tag>`: its image tag, the reviewer's version, for example `1.0.0`.

If you have the reviewer's source code instead of a delivered image, build the image yourself. In the root of the
source code, with the parameters in `.env.local` (see [Build and push the image](#build-and-push-the-image)):

```sh
make image image-scan image-push
```

Without `make`, the same with Docker:

```sh
docker build --pull --target runtime -t <reviewer image>:<image tag> .
docker push <reviewer image>:<image tag>
```

The rest of this README writes the image as `<reviewer image>:<image tag>`.

#### 4. Register a runner

Register a new runner only for the AI review jobs, with the runner tag **`ai-review`**. The AI review jobs run
only on runners with that runner tag (you may change it in the jobs' `tags`).

**Use a separate runner, not one that runs your other jobs.** The settings below allow only the reviewer image
and take every privilege from the job's container. Your other jobs break on such a runner: their images are
refused ("not present on list of allowed images"), and commands that need root rights, such as `apt-get
install`, fail ("Operation not permitted"). So:

- When you create the runner in GitLab (**Settings → CI/CD → Runners → New project runner**, or the same page
  of a group), set the runner tag `ai-review` and leave **Run untagged jobs** switched off. Then the runner takes
  only jobs with that tag, and your other jobs stay on your other runners.
- Do not add the runner tag `ai-review` or the settings below to a runner that already runs other jobs.
- One `gitlab-runner` installation can serve several runners: register the new one with
  `gitlab-runner register`, and it gets its own `[[runners]]` section in the same `config.toml`.
- If `gitlab-runner` runs as a system service (the usual Linux installation), register with
  **`sudo gitlab-runner register`**. Then the runner goes into the service's file,
  `/etc/gitlab-runner/config.toml`. Without `sudo`, `register` writes to `~/.gitlab-runner/config.toml` in your
  home folder instead. The service never reads that file, so the runner stays offline in GitLab. If that
  happened, copy the `[[runners]]` section into `/etc/gitlab-runner/config.toml` (with `sudo`), restart the
  service (`sudo systemctl restart gitlab-runner`) and delete `~/.gitlab-runner/config.toml`, which holds the
  runner's token.

The runner's `limit` is how many reviews run at the same time. Example section for the Docker executor in
`config.toml`; keep the `url`, `token` and other lines that `gitlab-runner register` wrote:

```toml
[[runners]]
  name = "ai-review"
  executor = "docker"
  limit = 5                          # reviews at the same time
  [runners.docker]
    privileged = false
    cap_drop = ["ALL"]
    security_opt = ["no-new-privileges"]
    allowed_images = ["<reviewer image>:*"]          # the reviewer image of step 3
```

One review job needs about 700 MiB of memory, 0.25 to 2 CPUs and 1 GiB of disk (see [Sizing](#sizing)).

The job prints lines starting with `sandbox: warning:` when the runner does not isolate it as strictly as the
service is (a read-only root filesystem, for example). These are warnings only; the job goes on.

#### 5. Set the CI/CD variables

Set the variables in **Settings → CI/CD → Variables** of the group that contains your projects, so every
project gets them. Do not mark them **Protected**: MR pipelines usually run on unprotected branches and would
not get them. Mark every secret **Masked**.

**Keep the secrets to the AI review jobs.** A CI/CD variable reaches every job of the pipeline — your tests and
build jobs too — unless it has an environment scope. The AI review jobs open the environment `ai-review`
(`environment: { name: ai-review, action: access }`, which deploys nothing), so set **Environments** to
`ai-review` on the secrets: `GITLAB_API_TOKEN`, `GITLAB_READ_TOKEN`, `AI_REVIEW_MODEL_API_KEY` and any
provider credentials. Then only the AI review jobs get them.

Always required:

- `GITLAB_API_TOKEN`: the bot's token (masked).
- `AI_REVIEW_MODEL_ADAPTER`: which provider, for example `openai`.
- `AI_REVIEW_MODEL`: the model id, as the provider names it.

What else depends on the provider:

| `AI_REVIEW_MODEL_ADAPTER` | Also required | Optional |
|---|---|---|
| `anthropic` | `AI_REVIEW_MODEL_API_KEY` | `AI_REVIEW_MODEL_BASE_URL` |
| `openai` | `AI_REVIEW_MODEL_API_KEY` | `AI_REVIEW_MODEL_BASE_URL`, e.g. `https://eu.api.openai.com/v1` for EU data residency |
| `gemini` | `AI_REVIEW_MODEL_API_KEY` (paid tier) | `AI_REVIEW_MODEL_BASE_URL` |
| `bedrock` | `AI_REVIEW_MODEL_REGION` and AWS credentials | `AI_REVIEW_MODEL_BASE_URL` |
| `azure_openai` | `AI_REVIEW_MODEL_BASE_URL`, e.g. `https://myresource.openai.azure.com` | `AI_REVIEW_MODEL_API_KEY`; without it Microsoft Entra ID is used |
| `vertex` | `AI_REVIEW_MODEL_PROJECT`, `AI_REVIEW_MODEL_REGION` and Google credentials | `AI_REVIEW_MODEL_BASE_URL` |
| `openai_compatible` | `AI_REVIEW_MODEL_BASE_URL`, e.g. `https://vllm.example.com/v1`, and `AI_REVIEW_MODEL_CONTEXT_WINDOW` | `AI_REVIEW_MODEL_API_KEY` |

Every variable, its values and its default: [Tier 1: CI/CD variables](#tier-1-cicd-variables).

#### Optional: try it on one MR without posting

To see what the reviewer would say about an MR before you add the AI review jobs to your project, run it from
your machine with `--dry-run`: it reads GitLab as usual and prints the review instead of posting it. Put the
variables of step 5 and `GITLAB_URL` into a private file, for example `trial.env`, one `NAME=value` per line, then:

```sh
docker run --rm --user 10001:10001 --read-only --cap-drop ALL --security-opt no-new-privileges \
  --tmpfs /tmp --tmpfs /work --env-file trial.env \
  <reviewer image>:<image tag> ai-review run --project <group of your project>/<name of your project> --mr <MR number> --dry-run
```

Delete `trial.env` afterwards; it holds the bot's token and the model key.

#### 6. Add the AI review jobs to your project

1. Print the two AI review jobs with your image filled in:

   ```sh
   docker run --rm <reviewer image>:<image tag> ai-review ci-template --image <reviewer image>:<image tag>
   ```

2. Paste them into your project's `.gitlab-ci.yml`, and add GitLab Secret Detection:

   ```yaml
   include:
     - template: Jobs/Secret-Detection.gitlab-ci.yml
   variables:
     AST_ENABLE_MR_PIPELINES: "true"   # Secret Detection runs in MR pipelines too

   # the AI review jobs, as ai-review ci-template printed them
   .ai-review:
     image:
       name: <reviewer image>:<image tag>
       entrypoint: [""]
     stage: test
     timeout: 35m
     tags: [ai-review]
     environment: { name: ai-review, action: access }
     # … the rest as printed
   ```

   Secret Detection is strongly recommended. Without its report the review still runs, but the summary note
   warns that the code was sent to the model without a secret scan.

3. Optional: add [`ai-review-rules.yaml`](#project-settings-ai-review-rulesyaml) to the repository root to
   change how strict the review is, add team rules, or switch the reviewer off with `enabled: false`. Without
   the file the defaults apply.

What you may change in the pasted jobs; leave everything else as printed:

| Key (in `.ai-review`) | As printed | Meaning |
|---|---|---|
| `image: name:` | `<reviewer image>:<image tag>` | The reviewer image. To upgrade the reviewer, change the image tag here |
| `stage` | `test` | The pipeline stage of the review jobs. The stage must exist in your pipeline |
| `timeout` | `35m` | Time limit of the review job. The review stops 3 minutes earlier and posts what it has |
| `tags` | `[ai-review]` | The runner tags of the runners that run the review jobs |
| `needs` | `secret_detection` | The jobs the review waits for. See below |

The jobs:

- **`ai-review`** runs in every MR pipeline. It fails the pipeline when the gate is blocked. If the reviewer
  itself has a problem (the provider is down, for example), the job ends with a warning and never fails the
  pipeline.
- **`ai-review: review now`** is a manual job. Start it for an extra review at any time. It never fails the
  pipeline.

The review waits for the `secret_detection` job and reads its report from the pipeline. It also reads the
reports of SAST, dependency scanning and Code Quality jobs (`artifacts:reports`) that finished before the review
started. To make the review wait for one of them, add that job to `needs` in `.ai-review`:

```yaml
  needs:
    - { job: secret_detection, artifacts: false, optional: true }
    - { job: semgrep-sast, artifacts: false }
```

#### 7. Check it works

Open an MR in the project. The `ai-review` job runs after `secret_detection`. If it finds a problem, the MR
gets a thread on the line and a comment headed **AI review**; the job log ends with the verdict (see [What the
job log shows](#what-the-job-log-shows)). If something is wrong, the job log says what (see [When something goes
wrong](#when-something-goes-wrong)). To see the settings an MR gets, run
`ai-review config show --project <group of your project>/<name of your project> --mr <MR number>` with the image
(see [Command reference](#command-reference)).

### Install Tier 2

Tier 2 runs the Review Service. You prepare GitLab and the runner as for any installation, make the
**deployment folder** that holds every file of the service, write the service's settings file into it, put the
service's secrets where your platform keeps secrets, start the service, and then point the CI jobs and the
comment webhooks at it. Steps 5 and 9 differ between Docker Compose, Kubernetes and AWS; the others are the same
for every platform. Do the steps in order: each one uses what the steps before it made.

#### Tier 2, step 1: check the requirements

- **GitLab 19.4 or later**, Free or any paid tier. The reviewer reads analyser reports through an API that
  GitLab added in 19.4.
- **An account with one model provider**, used through a company contract (see [Licensing](#licensing)).
- **GitLab runners** that can run Docker images (the Docker or Kubernetes executor), for the AI review jobs.
  Privileged mode is not needed.
- **A place for the service**, one of:
  - a Kubernetes cluster with Helm 3 or 4, an ingress controller and a storage class for block storage
    (`ReadWriteOnce`, not NFS);
  - one Linux machine with Docker Engine and the Compose plugin, about 4 CPUs, 7 GiB of memory and 10 GiB of
    disk (see [Sizing](#sizing));
  - on AWS: either of them (EKS, or EC2). ECS and Fargate are not supported: their persistent storage is a
    network file system, and the service's database needs block storage.
- **A machine to deploy from**, with Docker: the reviewer image's commands (`config init`, `deploy-files`) run
  in a container there. With Docker Compose it is the service's machine itself; with Kubernetes it is the
  machine where you run `kubectl` and `helm`.
- **A host name for the service** with a TLS certificate, for example `ai-review.example.com`.
- **Network:**
  - from the runners to the service (HTTPS), for the CI jobs;
  - from GitLab to the service (HTTPS), for the comment webhooks;
  - from the service to GitLab and to the model provider's endpoint (see [Network](#network)).

#### Tier 2, step 2: create the bot user and its tokens

1. Create a GitLab user for the reviewer, for example `ai-review-bot`. Its name appears on every review comment.
2. Give it the **Developer** role in the groups or projects to review. Developer is needed to read the
   pipeline's Secret Detection report.
3. Create a personal access token for it with the scope **`api`**. This token becomes the service's secret
   `GITLAB_API_TOKEN`. The service reads MRs and repository files with it, and posts, updates and resolves its
   own comments. It never touches other people's comments.
4. Optional: a second token of the same user with only the scope `read_repository`. It becomes the secret
   `GITLAB_READ_TOKEN`; the service then clones the code with it, and uses the `api` token only for the API.

Write the tokens down in a safe place for step 6; GitLab shows a token only once.

#### Tier 2, step 3: put the reviewer image in your registry

The reviewer is delivered as a Docker image, `<reviewer image>:<image tag>`. The service and the CI jobs both run
it. Put it into a registry that your runners and the service's platform can pull from:

```sh
docker pull <the image as you received it>
docker tag <the image as you received it> <reviewer image>:<image tag>
docker push <reviewer image>:<image tag>
```

- `<reviewer image>`: the image's name in your registry, for example `registry.example.com/platform/ai-review`.
- `<image tag>`: its image tag, the reviewer's version, for example `1.0.0`.

If you have the reviewer's source code instead of a delivered image, build it in the root of the source code with
`make image image-scan image-push` (parameters in `.env.local`, see [Build and push the
image](#build-and-push-the-image)), or with Docker: `docker build --pull --target runtime -t <reviewer image>:<image
tag> .` and `docker push <reviewer image>:<image tag>`.

The service runs the image **pinned by its digest**, so exactly the image you scanned runs. Print the digest after
the push:

```sh
docker inspect --format '{{index .RepoDigests 0}}' <reviewer image>:<image tag>
```

It prints one line, `<reviewer image>@sha256:<digest>`, for example
`registry.example.com/platform/ai-review@sha256:3e74…4c21`. Keep the whole line for step 9:

- Docker Compose: the whole line is the value of `AI_REVIEW_IMAGE`.
- Helm: the part before `@` is `image.repository`, the part after it (`sha256:…`) is `image.digest`.

The line begins with your registry's address when you inspect the image by its name in your registry. If it
begins with a bare name (`ai-review@sha256:…`), you inspected an image that exists only on this machine. That
works only for Docker Compose on this same machine; anywhere else the service cannot pull it. Push the image and
inspect it by its name in your registry, `<reviewer image>:<image tag>`.

#### Tier 2, step 4: register a runner for the AI review jobs

The AI review jobs still run in your projects' pipelines; in Tier 2 they only ask the service and wait. Register
a runner for them with the runner tag **`ai-review`**:

1. In GitLab, **Settings → CI/CD → Runners → New project runner** (or the same page of a group): set the runner
   tag `ai-review` and leave **Run untagged jobs** switched off, so the runner takes only these jobs.
2. On the runner's machine, register it. If `gitlab-runner` runs as a system service (the usual Linux
   installation), use **`sudo gitlab-runner register`**, so the runner goes into `/etc/gitlab-runner/config.toml`,
   the file the service reads. Without `sudo` it goes to `~/.gitlab-runner/config.toml`, which the service never
   reads, and the runner stays offline.
3. In `config.toml`, give the runner's section these settings; keep the `url`, `token` and other lines that
   `gitlab-runner register` wrote:

   ```toml
   [[runners]]
     name = "ai-review"
     executor = "docker"
     limit = 10                         # AI review jobs at the same time; in Tier 2 they only wait
     [runners.docker]
       privileged = false
       cap_drop = ["ALL"]
       security_opt = ["no-new-privileges"]
       allowed_images = ["<reviewer image>:*"]          # the reviewer image of step 3
   ```

4. Restart the runner service: `sudo systemctl restart gitlab-runner`.

Use a separate runner, not one that runs your other jobs: with these settings it refuses every other image and
every command that needs root rights.

#### Tier 2, step 5: make the deployment folder

Every file of the service lives in one folder, the **deployment folder**: first the deployment files that come
with the reviewer image, then the settings file (step 7) and, with Docker Compose, the secrets file (step 9).
Make it now, before the settings file: `deploy-files` writes only into a new or empty folder. Run every later
command of this installation in this folder.

**Docker Compose** (also on EC2): the folder is on the service's machine, for example `/opt/ai-review`. Write the
Compose bundle into it:

```sh
sudo mkdir /opt/ai-review && sudo chown "$(id -u):$(id -g)" /opt/ai-review && cd /opt/ai-review
docker run --rm -v "$PWD:/out" --user "$(id -u):$(id -g)" <reviewer image>:<image tag> \
  ai-review deploy-files compose --output /out
```

The folder now has `compose.yaml`, `service.env.example`, `Caddyfile.example` and `README.md`.

**Kubernetes with Helm** (also on EKS): the folder is on the machine where you run `kubectl` and `helm`, for
example `~/ai-review`. Write the Helm chart into its subfolder `chart`:

```sh
mkdir ~/ai-review && cd ~/ai-review
docker run --rm -v "$PWD:/out" --user "$(id -u):$(id -g)" <reviewer image>:<image tag> \
  ai-review deploy-files helm --output /out/chart
```

The folder now has the subfolder `chart`, the chart that `helm install` installs in step 9.

#### Tier 2, step 6: prepare the secrets

The service needs these values. Collect them now; step 9 says where each platform keeps them.

| Name | Required | Value | Where it comes from |
|---|---|---|---|
| `GITLAB_API_TOKEN` | yes | The bot user's token, scope `api` | Step 2 |
| `GITLAB_WEBHOOK_SECRET` | yes | A long random string. GitLab sends it with every comment it forwards to the service, and the service checks it | Generate it: `openssl rand -hex 32` |
| `GITLAB_READ_TOKEN` | no | The bot user's token, scope `read_repository` | Step 2 |
| `AI_REVIEW_MODEL_API_KEY` | depends on the provider | The provider's API key. Not needed for Bedrock, Vertex AI, or Azure OpenAI with Microsoft Entra ID | The provider's console |

Bedrock, Vertex AI, and Azure OpenAI without a key sign in with the cloud's own identity instead of a key: an
IAM role, a Google service account or workload identity, or a Microsoft Entra ID application. Step 9 shows how
the service gets it on each platform.

Never put these values into the settings file, a values file or version control.

#### Tier 2, step 7: write the settings file

The service's settings are one YAML file, `defaults.yaml`. It chooses the model; there is no default model.
`ai-review config init` writes it from the template in the image. Run it in the deployment folder of step 5:

```sh
docker run --rm -v "$PWD:/out" --user "$(id -u):$(id -g)" <reviewer image>:<image tag> \
  ai-review config init --adapter <adapter> --model <model id> --output /out/defaults.yaml
```

| Option | Required | Value |
|---|---|---|
| `--adapter` | yes | `anthropic`, `openai`, `gemini`, `bedrock`, `azure_openai`, `vertex` or `openai_compatible` |
| `--model` | yes | The model id, as the provider names it |
| `--verifier-model` | no | The model that double-checks findings. Default: `--model` |
| `--region` | `bedrock`, `vertex` | Bedrock: the AWS region. Vertex AI: the location, e.g. `europe-west4` or `global` |
| `--endpoint-host` | `azure_openai`, `openai_compatible` | The host name of the endpoint, e.g. `myresource.openai.azure.com` |
| `--context-window` | `openai_compatible` | The served model's context window, in tokens |

Then open `defaults.yaml` and decide two settings:

1. **Which projects are reviewed:** `projects.enabled_by_default`. The template says `false`: a project is
   reviewed only after it sets `enabled: true` in its `ai-review-rules.yaml`. Set `true` to review every project
   that has the AI review jobs, unless it sets `enabled: false`.
2. **Where the service reads its secrets:** the `secrets:` lines near the end of the file. Choose now where
   your platform keeps the secrets of step 6; step 9 shows how to put them there. Then write the lines of your
   choice:

   | The secrets are in | Platform | The `secrets:` lines |
   |---|---|---|
   | `service.env`, or a Kubernetes Secret given as environment variables | Docker Compose, Kubernetes | Keep the template's `provider: environment` |
   | A Kubernetes Secret mounted as files | Kubernetes | `provider: kubernetes`, and delete the `#` before the `kubernetes:` line |
   | Vault or OpenBao | Kubernetes | `provider: vault`, delete the `#` before the two `vault:` lines, and write your Vault's address |
   | AWS Secrets Manager | EKS, EC2 | `provider: aws`, delete the `#` before the `aws:` line, and write your region |

   For example, for AWS Secrets Manager:

   ```yaml
   secrets:
     provider: aws
     aws: { region: <region>, secret_id: ai-review/production }
   ```

Every other setting (budgets, limits, project defaults) is described in [The settings
file](#the-settings-file). Check the file:

```sh
docker run --rm -v "$PWD:/w" -w /w <reviewer image>:<image tag> ai-review config validate defaults.yaml
```

The deployment folder now has `defaults.yaml` next to the files of step 5. Leave it there: step 9 gives it to
the service. With Docker Compose, `compose.yaml` mounts `./defaults.yaml` of the folder into the service's
container; with Helm, `helm install … --set-file seedDefaults=defaults.yaml` puts it into the cluster. The service
reads it at its first start and whenever it changes. Keep the file afterwards: it is your installation's
settings ([Change settings without redeploying](#change-settings-without-redeploying)).

#### Tier 2, step 8: write down the service's environment

Besides its secrets, the service reads a few plain environment variables. Step 9 says where each platform keeps
them.

| Variable | Required | Value |
|---|---|---|
| `GITLAB_URL` | yes | The address at which the service reaches your GitLab, for example `https://gitlab.example.com`. On a test machine it may be an IP address, for example `http://172.20.223.204` for a GitLab in WSL |
| `AI_REVIEW_OIDC_ISSUER` | when `GITLAB_URL` is not GitLab's own address | GitLab's own address, its `external_url`. GitLab signs the CI jobs' ID tokens with it, and the service refuses tokens from another address. To see it: `curl <GITLAB_URL>/.well-known/openid-configuration` prints it as `issuer`, for example `http://localhost` |
| `AI_REVIEW_ADMINS` | yes | GitLab usernames, comma-separated, of the service's administrators. Only they may run `ai-review admin`: change the service's settings, create the comment webhooks, list and retry reviews, and read the usage report (`ai-review admin report`: the number of reviews, blocked pipelines, findings and tokens of a period) |
| `AI_REVIEW_MODEL_BASE_URL` | `azure_openai`, `openai_compatible` | The endpoint's URL, for example `https://myresource.openai.azure.com` |
| `AI_REVIEW_MODEL_PROJECT` | `vertex` | The Google Cloud project id |

The other variables are optional; [Environment variables](#environment-variables) lists them.

#### Tier 2, step 9: start the service

Choose your platform.

##### On one machine with Docker Compose

It suits one virtual machine, on your premises or in a cloud. Work in the deployment folder of step 5, for
example `/opt/ai-review`: it has `compose.yaml` and the settings file `defaults.yaml` of step 7.

1. **Secrets and environment:** create `service.env` from its template and fill it in with the values of steps 6
   and 8, one `NAME=value` per line:

   ```sh
   cp service.env.example service.env
   nano service.env              # or any editor
   chmod 0400 service.env        # only you can read it
   ```

   ```sh
   GITLAB_URL=https://gitlab.example.com
   # AI_REVIEW_OIDC_ISSUER=<GitLab's own address, only if GITLAB_URL is another one (step 8)>
   GITLAB_API_TOKEN=<the bot's api token>
   GITLAB_WEBHOOK_SECRET=<the random string of step 6>
   AI_REVIEW_ADMINS=<GitLab username>,<GitLab username>
   AI_REVIEW_MODEL_API_KEY=<the provider's key>
   ```

   The service reads its secrets from these environment variables: `secrets.provider: environment` in
   `defaults.yaml`. Never commit `service.env` or copy it elsewhere.
2. **Start** with the image pinned by digest (step 3). `AI_REVIEW_IMAGE` tells `compose.yaml` which image to run;
   every `docker compose` command in this folder needs it, so keep it exported:

   ```sh
   export AI_REVIEW_IMAGE=<reviewer image>@sha256:<digest>
   docker compose up -d
   docker compose ps                               # "healthy" after the first start
   docker compose exec ai-review ai-review secrets check   # "ok" for every secret
   ```

3. **HTTPS:** the service listens on `127.0.0.1:8080` only, in plain HTTP. Put Caddy in front of it, as the
   next section describes step by step. If port 8080 is taken, set `AI_REVIEW_HOST_PORT` to another port before
   `docker compose up` and give Caddy that port.
4. **Outbound traffic:** allow only DNS, GitLab and the model endpoint, with the host firewall or an egress
   proxy.

##### HTTPS for Docker Compose with Caddy

**Why.** The service answers only on `127.0.0.1:8080` of its machine (or the port in `AI_REVIEW_HOST_PORT`), in
plain HTTP, so nothing outside the machine can reach it. The CI jobs on the runners and GitLab's comment webhooks
must reach it over the network, encrypted, because their requests carry tokens. **Caddy**, a web server, does
that: it receives HTTPS on port 443 of the machine and passes each request on to the service. The bundle's
`Caddyfile.example` is its configuration.

1. **Choose the certificate.** It must name the service's host name, for example `ai-review.example.com`:

   | Your situation | Certificate | Line in the Caddyfile |
   |---|---|---|
   | The host name is in public DNS, points at the machine, and ports 80 and 443 of the machine are reachable from the internet | Caddy gets one from Let's Encrypt or ZeroSSL and renews it itself | none |
   | An internal host name, or the machine is not reachable from the internet | Your company's certificate for the host name: a certificate file (with its chain) and its key file | `tls /etc/caddy/cert.pem /etc/caddy/key.pem` |

   Caddy can also make certificates itself (`tls internal`), but clients trust them only after Caddy's root
   certificate is installed on them; the CI jobs refuse them. For a test on one machine use plain HTTP instead
   (see [Test on one machine without HTTPS](#test-on-one-machine-without-https)).
2. **Write the Caddyfile** in a subfolder `caddy` of the deployment folder:

   ```sh
   mkdir caddy && cp Caddyfile.example caddy/Caddyfile
   nano caddy/Caddyfile          # or any editor
   ```

   ```text
   ai-review.example.com {                     # the service's host name
   	reverse_proxy 127.0.0.1:8080            # the service's port: AI_REVIEW_HOST_PORT if you set it
   	# tls /etc/caddy/cert.pem /etc/caddy/key.pem   # only with your company's certificate
   }
   ```

   With your company's certificate, copy its two files into `caddy` as `cert.pem` and `key.pem`, and
   `chmod 0400 caddy/key.pem`.
3. **Check the Caddyfile:**

   ```sh
   docker run --rm -v "$PWD/caddy:/etc/caddy" caddy:2 caddy validate --config /etc/caddy/Caddyfile
   ```

4. **Run Caddy** as a container next to the service:

   ```sh
   docker run -d --name caddy --restart unless-stopped --network host \
     -v "$PWD/caddy:/etc/caddy" -v caddy-data:/data -v caddy-config:/config caddy:2
   ```

   - `--network host`: Caddy uses the machine's own network, so it listens on the machine's ports 80 and 443
     and reaches the service at `127.0.0.1`.
   - `-v "$PWD/caddy:/etc/caddy"`: the folder, not the single file, so a changed Caddyfile is seen.
   - `caddy-data`: Caddy keeps its certificates and their keys there. Keep this volume; without it Caddy asks for
     new certificates at every start.

   Instead of the container you can install Caddy on the machine from its package repository
   ([Install Caddy](https://caddyserver.com/docs/install)): it runs as the system service `caddy` and reads
   `/etc/caddy/Caddyfile`. Put the lines of point 2 there and run `sudo systemctl reload caddy`.
5. **Open the firewall** of the machine for port 443 from the runners and from GitLab, and for port 80 from the
   internet if Caddy gets a public certificate.
6. **Check** from another machine, for example a runner:

   ```sh
   curl -fsS https://ai-review.example.com/readyz     # {"status":"ready"}
   ```

   If it fails, `docker logs caddy` says why, for example that the certificate could not be obtained.

After a change of the Caddyfile: `docker exec -w /etc/caddy caddy caddy reload`.

##### Test on one machine without HTTPS

To try Tier 2 on one machine where GitLab, the runner and the service all run (for example GitLab in WSL), you
can leave Caddy out and use the service's plain HTTP port. Never do this in production: the requests carry
tokens unencrypted.

The service publishes its port on `127.0.0.1` only. A CI job runs in its own container, where `127.0.0.1` is the
job's container itself, so the job cannot reach the service there. Publish the port on the machine's own address
as well, and use that one address everywhere: for the CI jobs, the webhooks, the admin command and `GITLAB_URL`.

1. **The machine's address.** In WSL, `ip -4 addr show eth0` prints it, for example `172.20.223.204`. Below it is
   `<machine address>`.
2. **Publish the port on it.** In the deployment folder, create `compose.override.yaml`. Docker Compose reads it
   together with `compose.yaml` and adds its port to the one of `compose.yaml`, so the bundle's file stays as it
   came:

   ```yaml
   services:
     ai-review:
       ports:
         - "<machine address>:${AI_REVIEW_HOST_PORT:-8080}:8080"
   ```

3. **`service.env`:** `GITLAB_URL=http://<machine address>`, the address at which the service's container reaches
   GitLab (`localhost` in the container is the container itself). GitLab's own address (`external_url`) is
   usually another one, for example `http://localhost`: then also set `AI_REVIEW_OIDC_ISSUER` to it (step 8).
   `curl http://<machine address>/.well-known/openid-configuration` prints GitLab's own address as `issuer`.
4. **Start and check:**

   ```sh
   docker compose up -d
   curl -fsS http://<machine address>:8080/readyz     # {"status":"ready"}; the port in AI_REVIEW_HOST_PORT if set
   ```

5. **The CI jobs:** `AI_REVIEW_SERVICE_URL` is `http://<machine address>:8080` (step 11).
6. **GitLab's comment webhooks** go to the same address. GitLab calls addresses of the local network only when an
   administrator allows it: **Admin → Settings → Network → Outbound requests → Allow requests to the local network
   from webhooks and integrations**. In `admin.env` of step 13, `GITLAB_URL=http://<machine address>` and
   `AI_REVIEW_SERVICE_URL=http://<machine address>:8080`.

If the runner gives its jobs the machine's own network (`network_mode = "host"` in the runner's
`[runners.docker]` section of `config.toml`), the jobs reach `http://127.0.0.1:8080` as well, but the address of
point 1 works with every runner.

The machine's address can change, for example when WSL restarts. Then change it in `compose.override.yaml`, in
`GITLAB_URL` of `service.env` and in the CI/CD variable `AI_REVIEW_SERVICE_URL`, run `docker compose up -d`,
delete the projects' webhooks to the old address and run `ai-review admin webhooks sync` again.

##### On Kubernetes with Helm

The chart (Helm 3 or 4) runs exactly one replica, keeps the database on a `ReadWriteOnce` volume and comes
with a network policy that blocks all traffic you do not allow. Work in the deployment folder of step 5, for
example `~/ai-review`: it has the chart in `chart` and the settings file `defaults.yaml` of step 7.

1. **Namespace** that refuses privileged containers:

   ```sh
   kubectl create namespace ai-review
   kubectl label namespace ai-review pod-security.kubernetes.io/enforce=restricted
   ```

2. **Secrets:** put the values of step 6 where you chose in step 7. The chart follows `secrets.provider` in
   `defaults.yaml`:

   - **As environment variables** (`provider: environment` in `defaults.yaml`, step 7):

     ```sh
     kubectl -n ai-review create secret generic ai-review-env \
       --from-literal=GITLAB_API_TOKEN=<the bot's api token> \
       --from-literal=GITLAB_WEBHOOK_SECRET=<the random string of step 6> \
       --from-literal=AI_REVIEW_MODEL_API_KEY=<the provider's key>
     ```

     In the values file of point 4: `existingSecret: ai-review-env`.

   - **As files** mounted into the container, so the secrets never appear in the process environment
     (`provider: kubernetes` in `defaults.yaml`, step 7). Create the Secret the same way, named for example
     `ai-review-secrets`. In the values file: `secretFiles: { enabled: true, secretName: ai-review-secrets }`.
     The chart mounts the files where `secrets.kubernetes.directory` says.

   - **From Vault or OpenBao**, read by the service itself: put the values into a KV version 2 secret, one field
     per name (`vault kv put secret/ai-review GITLAB_API_TOKEN=… GITLAB_WEBHOOK_SECRET=… …`). In Vault, enable the
     Kubernetes auth method and a role bound to the service account `ai-review` in the namespace `ai-review`,
     with the audience `vault`, and a policy that reads that secret. `defaults.yaml` has `provider: vault` and
     the `vault:` lines of step 7: role `ai-review`, mount `secret`, path `ai-review`.

     No Kubernetes Secret is needed: the chart mounts a short-lived token of the service account, valid only for
     the audience `vault` (`vault.tokenAudience` in the values file), at `token_file`. Allow Vault's addresses in
     `networkPolicy.egress.secretStore` (with `ports: [8200]` if Vault listens there).

   - **From AWS Secrets Manager**, read by the service itself: see [On AWS](#on-aws). No Kubernetes Secret is
     needed.

   A store's own operator (for example the External Secrets Operator) can also write the values into a
   Kubernetes Secret for the first two ways. Typing a secret on the command line puts it in your shell history:
   clear it, or create the Secret from files (`--from-file=GITLAB_API_TOKEN=./token`).

3. **TLS certificate** for the service's host name, as a Secret, for example
   `kubectl -n ai-review create secret tls ai-review-tls --cert=<certificate file> --key=<key file>`, or made by
   cert-manager.
4. **Values file:** create `values.yaml` in the deployment folder (not `chart/values.yaml`, which holds the
   chart's defaults), with the environment of step 8 and your cluster's details:

   ```yaml
   gitlabUrl: <your GitLab address>              # GITLAB_URL, for example https://gitlab.example.com
   admins: [<GitLab username>, …]                # AI_REVIEW_ADMINS
   existingSecret: ai-review-env                 # as in point 2: or secretFiles, or nothing for Vault or AWS
   extraEnv:                                     # only what step 8 requires for your adapter, for example:
     - { name: AI_REVIEW_MODEL_BASE_URL, value: "https://myresource.openai.azure.com" }
   image:
     repository: <reviewer image>
     digest: sha256:<digest>                     # step 3
   ingress:
     className: <your ingress class>             # for example nginx
     host: <the service's host name>             # for example ai-review.example.com
     tlsSecret: ai-review-tls                    # point 3
   networkPolicy:
     ingressFrom:                                # the namespace of your ingress controller
       namespaceSelector: { matchLabels: { kubernetes.io/metadata.name: ingress-nginx } }
     egress:
       gitlab: { cidrs: [10.20.0.0/24] }         # GitLab's addresses
       proxy:  { cidrs: [10.40.0.5/32], ports: [3128] }   # an egress proxy to the model's public API, or:
       models: { cidrs: [10.30.0.0/16] }         # your own model server's addresses
       secretStore: { cidrs: [10.50.0.0/24] }    # Vault or AWS Secrets Manager, if the service reads one
   ```

   A network policy works with addresses, not host names. Allow GitLab's addresses and either your model
   server's addresses or an egress proxy that reaches the provider. Every value of the chart is described in
   `chart/values.yaml`. If the registry needs a login, add `imagePullSecrets`.
5. **Install**, giving the settings file of step 7:

   ```sh
   helm install ai-review ./chart -n ai-review -f values.yaml --set-file seedDefaults=defaults.yaml
   kubectl -n ai-review rollout status deployment/ai-review
   kubectl -n ai-review exec deploy/ai-review -- ai-review secrets check     # "ok" for every secret
   ```

For a keyless cloud model (Bedrock, Vertex AI, Azure OpenAI with Entra ID), give the pod a cloud identity through
its service account: `serviceAccount.annotations` in the values file, for example
`eks.amazonaws.com/role-arn: <role ARN>` on EKS. The next section shows it for AWS.

##### On AWS

| Option | When |
|---|---|
| EKS with the Helm chart | You have an EKS cluster. Recommended |
| EC2 with Docker Compose | No Kubernetes |
| ECS or Fargate | Not supported: Fargate's persistent storage is a network file system, and the database needs block storage |

**On EKS**, follow [On Kubernetes with Helm](#on-kubernetes-with-helm) with these choices:

1. **Secrets in AWS Secrets Manager.** Store the values of step 6 as one secret whose value is a JSON object, one
   key per name. Write the JSON into a file, for example `ai-review-secrets.json`:

   ```json
   {"GITLAB_API_TOKEN": "<the bot's api token>", "GITLAB_WEBHOOK_SECRET": "<the random string of step 6>"}
   ```

   ```sh
   aws secretsmanager create-secret --name ai-review/production --secret-string file://ai-review-secrets.json
   rm ai-review-secrets.json
   ```

   The service reads it itself: `defaults.yaml` has `provider: aws` and the `aws:` line of step 7, with this
   secret's name as `secret_id`. Leave `existingSecret` and `secretFiles` out of the values file. The pod's IAM
   role (point 2) must allow `secretsmanager:GetSecretValue` on that secret (and `kms:Decrypt` if it is
   encrypted with your own key). Allow
   Secrets Manager's addresses, for example of a VPC interface endpoint (`secretsmanager`), in
   `networkPolicy.egress.secretStore`.
2. **The pod's IAM role:** create an IAM role that trusts the cluster's service account `ai-review` in the
   namespace `ai-review` (IRSA or EKS Pod Identity). It allows what the service reads with it: the secret of
   point 1, and for Bedrock without keys only `bedrock:InvokeModel` and `bedrock:InvokeModelWithResponseStream`
   on your models. With IRSA, in the values file:
   `serviceAccount: { annotations: { eks.amazonaws.com/role-arn: <role ARN> } }`.
3. **Storage:** `persistence.storageClass`: an encrypted `gp3` class of the EBS CSI driver.
4. **Ingress:** the AWS Load Balancer Controller, `ingress.className: alb`, with an ACM certificate in its
   annotations.
5. **Network policy:** needs the VPC CNI's network policy feature or Calico. Reach Bedrock through an egress proxy
   or a VPC interface endpoint (`bedrock-runtime`), whose addresses you can list in `networkPolicy.egress`.
6. **Instance metadata** of the nodes: IMDSv2 only, hop limit 1, so pods cannot use the node's role.

**On EC2**, follow [On one machine with Docker Compose](#on-one-machine-with-docker-compose) with these choices:

1. One instance in a private subnet, with an encrypted EBS volume for Docker's data. Administer it through SSM
   Session Manager, without an SSH port.
2. **Secrets**, one of:
   - `service.env` as in point 1 of Docker Compose;
   - **AWS Secrets Manager, read by the service itself** (`provider: aws` in `defaults.yaml`, step 7). Store the
     secret as on EKS (point 1 above), and leave the secrets out of `service.env`. The instance's role must
     allow `secretsmanager:GetSecretValue` on that secret (and `kms:Decrypt` if it is encrypted with your own
     key). Add `secretsmanager.<region>.amazonaws.com` to the allowed outbound hosts.
3. **Bedrock without keys:** give the instance a role (instance profile) that allows only `bedrock:InvokeModel`
   and `bedrock:InvokeModelWithResponseStream` on your models.
4. **Instance metadata:** IMDSv2 only. If the service uses the instance's role (Bedrock without keys, or
   Secrets Manager), set the hop limit to 2: the service runs in a container, one network hop further than the
   instance, and the default hop limit of 1 stops the answer before it reaches the container. AWS notes that
   container services may need a bigger hop limit ([how IMDSv2
   works](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/instance-metadata-v2-how-it-works.html)).
5. **HTTPS:** an Application Load Balancer with an ACM certificate in front of the instance's reverse proxy.
6. **Backups:** EBS snapshots of the Docker volume `ai-review-data` (AWS Backup or Data Lifecycle Manager).

#### Tier 2, step 10: check the service

From your machine:

```sh
curl -fsS https://<the service's host name>/readyz        # {"status":"ready"}
```

If it does not answer `ready`, read the service's log (`docker compose logs ai-review`, or
`kubectl -n ai-review logs deploy/ai-review`) and see [Installation problems](#installation-problems).

#### Tier 2, step 11: point the CI jobs at the service

In **Settings → CI/CD → Variables** of the group that contains your projects, add:

| Variable | Value | Masked | Protected |
|---|---|---|---|
| `AI_REVIEW_SERVICE_URL` | `https://<the service's host name>` | no | no |

It is the only CI/CD variable Tier 2 needs. The CI jobs prove who they are to the service with GitLab ID tokens;
they hold no token or key.

#### Tier 2, step 12: add the AI review jobs to your project

1. Print the two AI review jobs with your image filled in:

   ```sh
   docker run --rm <reviewer image>:<image tag> ai-review ci-template --image <reviewer image>:<image tag>
   ```

2. Paste them into your project's `.gitlab-ci.yml`, and add GitLab Secret Detection:

   ```yaml
   include:
     - template: Jobs/Secret-Detection.gitlab-ci.yml
   variables:
     AST_ENABLE_MR_PIPELINES: "true"   # Secret Detection runs in MR pipelines too

   # the AI review jobs, as ai-review ci-template printed them
   .ai-review:
     image:
       name: <reviewer image>:<image tag>
       entrypoint: [""]
     stage: test
     timeout: 35m
     tags: [ai-review]
     environment: { name: ai-review, action: access }
     # … the rest as printed
   ```

   Secret Detection is strongly recommended. Without its report the review still runs, but the summary note
   warns that the code was sent to the model without a secret scan.

   What you may change in the pasted jobs; leave everything else as printed:

   | Key (in `.ai-review`) | As printed | Meaning |
   |---|---|---|
   | `image: name:` | `<reviewer image>:<image tag>` | The reviewer image. To upgrade the reviewer, change the image tag here |
   | `stage` | `test` | The pipeline stage of the review jobs. The stage must exist in your pipeline |
   | `timeout` | `35m` | Time limit of the job. If the review is still running when it ends, the review goes on in the service; Retry the job to get its outcome |
   | `tags` | `[ai-review]` | The runner tags of the runners that run the review jobs |
   | `needs` | `secret_detection` | The jobs the review waits for. Add SAST, dependency scanning or Code Quality jobs to make the review wait for their reports |

   The jobs: **`ai-review`** runs in every MR pipeline and fails the pipeline when the gate is blocked; a
   problem of the reviewer or the service ends it with a warning, never a failure. **`ai-review: review now`**
   is a manual job for an extra review at any time; it never fails the pipeline.

3. If `projects.enabled_by_default` is `false` (step 7), add `ai-review-rules.yaml` to the repository root of the
   project's default branch:

   ```yaml
   version: 1
   enabled: true
   ```

   Without it the job passes with "AI review is not enabled for this project". The file can also change how
   strict the review is and add team rules (see [Project settings](#project-settings-ai-review-rulesyaml)).

#### Tier 2, step 13: forward comments to the service

The service learns about `/ai-review` comments through a webhook in each project (GitLab Free has no group
webhooks for comments). The admin command creates the missing ones. Run it from your machine:

1. Create a personal access token for yourself with the scopes `api` and `read_user`. You need the Maintainer
   role in the projects. Your GitLab username must be in `AI_REVIEW_ADMINS` (step 8).
2. Put the admin command's variables into a private file, for example `admin.env`:

   ```sh
   GITLAB_URL=https://gitlab.example.com
   GITLAB_TOKEN=<your own token>
   AI_REVIEW_SERVICE_URL=https://<the service's host name>
   GITLAB_WEBHOOK_SECRET=<the random string of step 6>
   ```

3. Run it, first without changing anything:

   ```sh
   docker run --rm --env-file admin.env <reviewer image>:<image tag> ai-review admin webhooks sync --dry-run
   docker run --rm --env-file admin.env <reviewer image>:<image tag> ai-review admin webhooks sync
   ```

   Add `--group <group>` to limit it to one group. It adds the webhook to every project that is enabled, and
   skips projects that forbid external processing. Run it again when projects are enabled, by hand or from a
   scheduled pipeline. Without a webhook a project still gets reviews in its pipelines; only the comment
   commands do nothing.

If the service has a private address, a GitLab administrator must allow it in **Admin → Settings → Network →
Outbound requests → Allow requests to the local network from webhooks and integrations**.

#### Tier 2, step 14: check it works

- [ ] `curl -fsS https://<the service's host name>/readyz` answers `{"status":"ready"}`.
- [ ] `ai-review secrets check`, run in the service's container, prints `ok` for every secret.
- [ ] `docker run --rm --env-file admin.env <reviewer image>:<image tag> ai-review admin configuration get`
  prints the settings file.
- [ ] An MR in an enabled project runs the `ai-review` job; its log ends with the verdict, and the MR gets threads
  and the **AI review** comment if anything is open.
- [ ] The comment `/ai-review` on that MR reviews it again.

### Upgrade from Tier 1 to Tier 2

**What changes.** In Tier 1 every setting is a CI/CD variable of your group, and the review job reads them. In
Tier 2 the Review Service does the reviews, so the same settings move to the service. Each Tier 1 variable goes
to one of three places:

- **the service's secrets**: the bot's tokens and the model key;
- **the service's settings file**, `defaults.yaml`: which model, and the limits;
- **the service's environment variables**: a few addresses and ids.

**What stays.** The bot user and its tokens, the reviewer image in your registry, the runner with the runner tag
`ai-review`, and your projects: their AI review jobs and their `ai-review-rules.yaml`. Every MR keeps its review,
because the state of each MR is in GitLab (its summary note, or a draft note of the bot user), and the service
carries on from it.

Your group ends with only one CI/CD variable, `AI_REVIEW_SERVICE_URL`. Tier 1 keeps reviewing until step 9, so
your MRs are reviewed all the way through.

#### 1. Check the requirements of the service

- **A place for the service**, one of:
  - a Kubernetes cluster with Helm 3 or 4, an ingress controller and a storage class for block storage
    (`ReadWriteOnce`, not NFS);
  - one Linux machine with Docker Engine and the Compose plugin, about 4 CPUs, 7 GiB of memory and 10 GiB of
    disk (see [Sizing](#sizing));
  - on AWS: EKS or EC2 (see [On AWS](#on-aws)). ECS and Fargate are not supported.
- **A machine to deploy from**, with Docker: the reviewer image's commands run in a container there. With
  Docker Compose it is the service's machine itself; with Kubernetes it is the machine where you run `kubectl`
  and `helm`.
- **A host name for the service** with a TLS certificate, for example `ai-review.example.com`.
- **Network:** from the runners and from GitLab to the service (HTTPS); from the service to GitLab and to the
  model provider's endpoint (see [Network](#network)).

#### 2. Write down your Tier 1 values

Open **Settings → CI/CD → Variables** of the group that contains your projects. Write down the value of each
variable you set, in a safe place. GitLab does not show the value of a masked variable: take those from your
password store, or create new ones (a new token for the bot user, a new key at the model provider).

| Tier 1 variable | Where its value goes in Tier 2 | Step |
|---|---|---|
| `GITLAB_API_TOKEN` | A secret of the service, same name | 6 |
| `GITLAB_READ_TOKEN` | A secret of the service, same name | 6 |
| `AI_REVIEW_MODEL_API_KEY` | A secret of the service, same name | 6 |
| `AI_REVIEW_MODEL_ADAPTER` | The settings file: `--adapter` of `config init` | 5 |
| `AI_REVIEW_MODEL` | The settings file: `--model` | 5 |
| `AI_REVIEW_VERIFIER_MODEL` | The settings file: `--verifier-model` | 5 |
| `AI_REVIEW_MODEL_REGION` | The settings file: `--region` | 5 |
| `AI_REVIEW_MODEL_CONTEXT_WINDOW` | The settings file: `--context-window` | 5 |
| `AI_REVIEW_MODEL_BASE_URL` | Azure OpenAI and `openai_compatible`: its host goes to `--endpoint-host`, and the whole URL becomes an environment variable of the service, same name. Other providers: `model.connection.base_url` in the settings file | 5, 6 |
| `AI_REVIEW_MODEL_PROJECT` | An environment variable of the service, same name | 6 |
| `AI_REVIEW_TRIAGE_MODEL` | The settings file: `model.triage_model` | 5 |
| `AI_REVIEW_MAX_INPUT_TOKENS` | The settings file: `budget.per_review.max_input_tokens` | 5 |
| `AI_REVIEW_MAX_OUTPUT_TOKENS` | The settings file: `budget.per_review.max_output_tokens` | 5 |
| `AI_REVIEW_MAX_CONCURRENCY` | The settings file: `model.max_concurrency_per_review` | 5 |
| `AI_REVIEW_MAX_WORKSPACE_MB` | The settings file: `review_process.max_workspace_mb` | 5 |
| `AI_REVIEW_PROJECT_FILE`, `LOG_LEVEL` | Environment variables of the service, same names | 6 |
| `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `GOOGLE_APPLICATION_CREDENTIALS`, `AZURE_*` | The service's own cloud identity instead: an IAM role, a service account | 6 |

A variable you never set had its default; you need not write it down.

#### 3. Print the image's digest

The service runs the reviewer image **pinned by its digest**, so exactly the image you scanned runs. Take the image
your projects' AI review jobs use (`image: name:` in their `.gitlab-ci.yml`) and print its digest:

```sh
docker pull <reviewer image>:<image tag>
docker inspect --format '{{index .RepoDigests 0}}' <reviewer image>:<image tag>
```

It prints one line, `<reviewer image>@sha256:<digest>`, for example
`registry.example.com/platform/ai-review@sha256:3e74…4c21`. Keep the whole line for step 6:

- Docker Compose: the whole line is the value of `AI_REVIEW_IMAGE`.
- Helm: the part before `@` is `image.repository`, the part after it (`sha256:…`) is `image.digest`.

The line begins with your registry's address when you inspect the image by its name in your registry. If it
begins with a bare name (`ai-review@sha256:…`), you inspected an image that exists only on this machine. That
works only for Docker Compose on this same machine; anywhere else the service cannot pull it. Push the image and
inspect it by its name in your registry, `<reviewer image>:<image tag>`.

#### 4. Make the deployment folder

Every file of the service lives in one folder, the **deployment folder**: first the deployment files that come
with the reviewer image, then the settings file (step 5) and, with Docker Compose, the secrets file (step 6).
Make it now, before the settings file: `deploy-files` writes only into a new or empty folder. Run every later
command of this upgrade in this folder.

**Docker Compose** (also on EC2): the folder is on the service's machine, for example `/opt/ai-review`:

```sh
sudo mkdir /opt/ai-review && sudo chown "$(id -u):$(id -g)" /opt/ai-review && cd /opt/ai-review
docker run --rm -v "$PWD:/out" --user "$(id -u):$(id -g)" <reviewer image>:<image tag> \
  ai-review deploy-files compose --output /out
```

The folder now has `compose.yaml`, `service.env.example`, `Caddyfile.example` and `README.md`.

**Kubernetes with Helm** (also on EKS): the folder is on the machine where you run `kubectl` and `helm`, for
example `~/ai-review`, with the Helm chart in its subfolder `chart`:

```sh
mkdir ~/ai-review && cd ~/ai-review
docker run --rm -v "$PWD:/out" --user "$(id -u):$(id -g)" <reviewer image>:<image tag> \
  ai-review deploy-files helm --output /out/chart
```

#### 5. Write the settings file

In the deployment folder, run `ai-review config init` with the values of step 2. Leave out an option whose
variable you did not set:

```sh
docker run --rm -v "$PWD:/out" --user "$(id -u):$(id -g)" <reviewer image>:<image tag> \
  ai-review config init --output /out/defaults.yaml \
    --adapter <AI_REVIEW_MODEL_ADAPTER> \
    --model <AI_REVIEW_MODEL> \
    --verifier-model <AI_REVIEW_VERIFIER_MODEL> \
    --region <AI_REVIEW_MODEL_REGION> \
    --endpoint-host <the host of AI_REVIEW_MODEL_BASE_URL, Azure OpenAI and openai_compatible only> \
    --context-window <AI_REVIEW_MODEL_CONTEXT_WINDOW>
```

For example, Tier 1 with only `AI_REVIEW_MODEL_ADAPTER=openai` and `AI_REVIEW_MODEL=<model id>` set becomes
`config init --output /out/defaults.yaml --adapter openai --model <model id>`. The command writes
`defaults.yaml` into the deployment folder.

Then open `defaults.yaml` in an editor and change these lines:

1. **Keep every project reviewed.** Tier 1 reviewed every project that has the AI review jobs. The template
   reviews only projects that switch themselves on, so set:

   ```yaml
   projects:
     enabled_by_default: true
   ```

2. **The limits you set in Tier 1**, each only if you set it. The file already has these lines with the
   defaults; change the number in place:

   | Tier 1 variable | The line in `defaults.yaml` | Change |
   |---|---|---|
   | `AI_REVIEW_MAX_CONCURRENCY` | `max_concurrency_per_review: 4`, under `model:` | `4` |
   | `AI_REVIEW_MAX_INPUT_TOKENS` | `per_review: { max_input_tokens: 300000, …`, under `budget:` | `300000` |
   | `AI_REVIEW_MAX_OUTPUT_TOKENS` | the same line: `max_output_tokens: 30000` | `30000` |
   | `AI_REVIEW_MAX_WORKSPACE_MB` | `max_workspace_mb: 1024`, under `review_process:` | `1024` |

   `AI_REVIEW_TRIAGE_MODEL` has no line yet: add `triage_model: <AI_REVIEW_TRIAGE_MODEL>` under `model:`, with the
   same indent as `max_concurrency_per_review`.
3. **An endpoint override** (`AI_REVIEW_MODEL_BASE_URL` with Anthropic, OpenAI, Gemini, Bedrock or Vertex AI):
   add `base_url: <AI_REVIEW_MODEL_BASE_URL>` under `model.connection`, and add its host to
   `network.allowed_hosts`.
4. **Where the service reads its secrets:** keep `provider: environment` under `secrets:`. Step 6 puts the
   secrets into the service's environment, as Tier 1 had them in CI/CD variables. To read them from Vault or AWS
   Secrets Manager instead, write the lines that [Tier 2, step 7](#tier-2-step-7-write-the-settings-file) shows.

Check the file:

```sh
docker run --rm -v "$PWD:/w" -w /w <reviewer image>:<image tag> ai-review config validate defaults.yaml
```

**What happens to this file.** Leave `defaults.yaml` in the deployment folder; step 6 gives it to the service.
With Docker Compose, `compose.yaml` mounts `./defaults.yaml` of the folder into the service's container. With
Helm, `helm install … --set-file seedDefaults=defaults.yaml` puts it into the cluster. The service reads it at
its first start and whenever it changes. Keep the file afterwards: it is your installation's settings, and
[Change settings without redeploying](#change-settings-without-redeploying) says how to change them later.

The settings file has more settings that Tier 1 did not have, such as a daily token budget (`budget.daily`);
[The settings file](#the-settings-file) describes them all.

#### 6. Give the service its secrets and environment, and start it

The values of step 2 that go to secrets and environment variables keep their Tier 1 names. Two values are new:

- `GITLAB_WEBHOOK_SECRET`: a secret that GitLab sends with every comment it forwards to the service. Create it
  with `openssl rand -hex 32` and keep it for step 11.
- `AI_REVIEW_ADMINS`: the GitLab usernames, comma-separated, of the service's administrators. Only they may run
  `ai-review admin`: change the service's settings, create the comment webhooks (step 11), list and retry
  reviews, and read the usage report (`ai-review admin report`: the number of reviews, blocked pipelines,
  findings and tokens of a period).

**Cloud credentials.** In Tier 1 the job may have signed in to Bedrock, Vertex AI or Azure with keys in CI/CD
variables (`AWS_ACCESS_KEY_ID`, `GOOGLE_APPLICATION_CREDENTIALS`, `AZURE_CLIENT_SECRET`, …). The service uses its
own identity instead: an IAM role for the machine or the pod on AWS ([On AWS](#on-aws)), a workload identity on
Google Cloud or Azure (`serviceAccount.annotations` in the values file below).

##### Docker Compose

In the deployment folder, for example `/opt/ai-review`, which has `compose.yaml` and `defaults.yaml`:

1. Create `service.env` from its template:

   ```sh
   cp service.env.example service.env
   nano service.env              # or any editor
   ```

   Write these lines into it, one `NAME=value` per line, then make it readable only by you with
   `chmod 0400 service.env`:

   ```sh
   GITLAB_URL=<the address at which the service reaches GitLab, for example https://gitlab.example.com>
   AI_REVIEW_OIDC_ISSUER=<GitLab's own address, only if GITLAB_URL is another one>
   GITLAB_API_TOKEN=<GITLAB_API_TOKEN of step 2>
   GITLAB_READ_TOKEN=<GITLAB_READ_TOKEN of step 2, if you had one>
   GITLAB_WEBHOOK_SECRET=<the random string>
   AI_REVIEW_ADMINS=<GitLab username>,<GitLab username>
   AI_REVIEW_MODEL_API_KEY=<AI_REVIEW_MODEL_API_KEY of step 2>
   # only if you had them in Tier 1:
   AI_REVIEW_MODEL_BASE_URL=<AI_REVIEW_MODEL_BASE_URL, Azure OpenAI and openai_compatible>
   AI_REVIEW_MODEL_PROJECT=<AI_REVIEW_MODEL_PROJECT>
   LOG_LEVEL=<LOG_LEVEL>
   ```

   Never commit `service.env` or copy it elsewhere.
2. Start the service with the digest of step 3. `AI_REVIEW_IMAGE` tells `compose.yaml` which image to run;
   every `docker compose` command in this folder needs it, so keep it exported:

   ```sh
   export AI_REVIEW_IMAGE=<reviewer image>@sha256:<digest>
   docker compose up -d
   docker compose ps                               # "healthy" after the first start
   docker compose exec ai-review ai-review secrets check   # "ok" for every secret
   ```

3. **HTTPS:** the service listens on `127.0.0.1:8080` only, in plain HTTP. Put Caddy in front of it:
   [HTTPS for Docker Compose with Caddy](#https-for-docker-compose-with-caddy) describes it step by step, and
   [Test on one machine without HTTPS](#test-on-one-machine-without-https) a test without it. If port 8080 is
   taken, set `AI_REVIEW_HOST_PORT` to another port before `docker compose up` and give Caddy that port (see
   [Installation problems](#installation-problems)).
4. **Outbound traffic:** allow only DNS, GitLab and the model endpoint, with the host firewall or an egress
   proxy.

##### Kubernetes with Helm

In the deployment folder, for example `~/ai-review`, which has `chart` and `defaults.yaml`:

1. Create the namespace, refusing privileged containers:

   ```sh
   kubectl create namespace ai-review
   kubectl label namespace ai-review pod-security.kubernetes.io/enforce=restricted
   ```

2. Put the secrets into a Kubernetes Secret:

   ```sh
   kubectl -n ai-review create secret generic ai-review-env \
     --from-literal=GITLAB_API_TOKEN=<GITLAB_API_TOKEN of step 2> \
     --from-literal=GITLAB_WEBHOOK_SECRET=<the random string> \
     --from-literal=AI_REVIEW_MODEL_API_KEY=<AI_REVIEW_MODEL_API_KEY of step 2>
   ```

   Add `--from-literal=GITLAB_READ_TOKEN=<GITLAB_READ_TOKEN of step 2>` if you had it. Typing a secret on the
   command line puts it in your shell history: clear it, or create the Secret from files
   (`--from-file=GITLAB_API_TOKEN=./token`).
3. Put the service's TLS certificate into a Secret, for example
   `kubectl -n ai-review create secret tls ai-review-tls --cert=<certificate file> --key=<key file>`, or let
   cert-manager make it.
4. Create `values.yaml` in the deployment folder (not `chart/values.yaml`, which holds the chart's defaults):

   ```yaml
   gitlabUrl: https://gitlab.example.com
   admins: [<GitLab username>, …]                # AI_REVIEW_ADMINS
   existingSecret: ai-review-env                 # point 2
   logLevel: <LOG_LEVEL>                         # only if you had it
   extraEnv:                                     # only those you had in Tier 1
     - { name: AI_REVIEW_MODEL_BASE_URL, value: "<AI_REVIEW_MODEL_BASE_URL>" }
     - { name: AI_REVIEW_MODEL_PROJECT, value: "<AI_REVIEW_MODEL_PROJECT>" }
   image:
     repository: <reviewer image>
     digest: sha256:<digest>                     # step 3
   ingress:
     className: <your ingress class>             # for example nginx
     host: <the service's host name>             # for example ai-review.example.com
     tlsSecret: ai-review-tls                    # point 3
   networkPolicy:
     ingressFrom:                                # the namespace of your ingress controller
       namespaceSelector: { matchLabels: { kubernetes.io/metadata.name: ingress-nginx } }
     egress:
       gitlab: { cidrs: [10.20.0.0/24] }         # GitLab's addresses
       proxy:  { cidrs: [10.40.0.5/32], ports: [3128] }   # an egress proxy to the model's public API, or:
       models: { cidrs: [10.30.0.0/16] }         # your own model server's addresses
   ```

   A network policy works with addresses, not host names. Every value of the chart is described in
   `chart/values.yaml`. If the registry needs a login, add `imagePullSecrets`.
5. Install the chart with the settings file of step 5:

   ```sh
   helm install ai-review ./chart -n ai-review -f values.yaml --set-file seedDefaults=defaults.yaml
   kubectl -n ai-review rollout status deployment/ai-review
   kubectl -n ai-review exec deploy/ai-review -- ai-review secrets check     # "ok" for every secret
   ```

On AWS, also make the choices of [On AWS](#on-aws): storage, ingress, network policy and instance metadata.

#### 7. Check the service

From your machine:

```sh
curl -fsS https://<the service's host name>/readyz        # {"status":"ready"}
```

If it does not answer `ready`, read the service's log (`docker compose logs ai-review`, or
`kubectl -n ai-review logs deploy/ai-review`) and see [Installation problems](#installation-problems).

#### 8. Keep the runner

The AI review jobs still run on the runner with the runner tag `ai-review`. Nothing changes there. You may raise
its `limit` in `config.toml`: in Tier 2 the jobs only wait for the service.

#### 9. Switch the CI jobs to the service

In **Settings → CI/CD → Variables** of the group, add `AI_REVIEW_SERVICE_URL` with the value
`https://<the service's host name>`, not masked, not protected. From the next pipeline on, the AI review jobs ask
the service instead of reviewing themselves. Push a commit to an open MR to see the first review through the
service.

#### 10. Delete the Tier 1 variables

In the same page, delete every variable of step 2: `GITLAB_API_TOKEN`, `GITLAB_READ_TOKEN`, every
`AI_REVIEW_MODEL_*`, `AI_REVIEW_VERIFIER_MODEL`, `AI_REVIEW_TRIAGE_MODEL`, every `AI_REVIEW_MAX_*`,
`AI_REVIEW_PROJECT_FILE`, `LOG_LEVEL` and the cloud credentials. Keep `AI_REVIEW_SERVICE_URL`. While
`AI_REVIEW_SERVICE_URL` is set the jobs ignore the others, but a token left there can still be read by anyone
who can change a pipeline.

#### 11. Switch on the comment commands

Tier 1 had no comment commands. The service learns about `/ai-review` comments through a webhook in each project.
The admin command creates the missing ones; run it from your machine:

1. Create a personal access token for yourself with the scopes `api` and `read_user`. You need the Maintainer
   role in the projects, and your GitLab username must be in `AI_REVIEW_ADMINS` (step 6).
2. Put the admin command's variables into a private file, for example `admin.env`:

   ```sh
   GITLAB_URL=https://gitlab.example.com
   GITLAB_TOKEN=<your own token>
   AI_REVIEW_SERVICE_URL=https://<the service's host name>
   GITLAB_WEBHOOK_SECRET=<the random string of step 6>
   ```

3. Run it, first without changing anything:

   ```sh
   docker run --rm --env-file admin.env <reviewer image>:<image tag> ai-review admin webhooks sync --dry-run
   docker run --rm --env-file admin.env <reviewer image>:<image tag> ai-review admin webhooks sync
   ```

If the service has a private address, a GitLab administrator must allow it in **Admin → Settings → Network →
Outbound requests → Allow requests to the local network from webhooks and integrations**. Without a webhook a
project still gets reviews in its pipelines; only the comment commands do nothing.

#### Back to Tier 1

Delete `AI_REVIEW_SERVICE_URL` and set the variables of step 2 again. The MRs keep their reviews.

### Upgrade the reviewer, back up, uninstall

| | Tier 1 | Tier 2 with Helm | Tier 2 with Docker Compose |
|---|---|---|---|
| Upgrade | A new image tag in `image: name:` of the AI review jobs in your projects | `helm upgrade` with the new image digest. The old pod stops first; a running review finishes its current step and resumes after the start. Also change the image tag in your projects' AI review jobs | Export the new `AI_REVIEW_IMAGE`, then `docker compose up -d`. Also change the image tag in your projects' AI review jobs |
| Back up | Nothing to back up: each MR's state is in its summary note, or in a draft note of the bot while nothing is open | Snapshots of the volume | Snapshots of the `ai-review-data` volume |
| Uninstall | Remove the AI review jobs from your projects | `helm uninstall ai-review -n ai-review`. The volume is kept; delete its PersistentVolumeClaim to delete the data | `docker compose down`; `docker compose down -v` also deletes the data |

After uninstalling the service, delete the group variable `AI_REVIEW_SERVICE_URL` and the projects' webhooks to
`/v1/gitlab-events`. The review state of every MR stays in GitLab, so a new service can carry on.

## Configuration

### Tier 1: CI/CD variables

A Tier 1 installation has no settings file: these CI/CD variables are all of the installation's settings. Set
them on the group, or on a project to change them for that project only. Each project changes the review itself
(whether it runs, strictness, team rules, ignored files) in its own
[`ai-review-rules.yaml`](#project-settings-ai-review-rulesyaml), which the Tier 1 job reads from the MR's target
branch.

**GitLab**

| Variable | Required | Value | Default |
|---|---|---|---|
| `GITLAB_API_TOKEN` | yes | The bot user's token, scope `api`. Masked. | — |
| `GITLAB_READ_TOKEN` | no | A token of the bot user with scope `read_repository`, used only to clone the code. Masked. | `GITLAB_API_TOKEN` |

**The model**

| Variable | Required | Value | Default |
|---|---|---|---|
| `AI_REVIEW_MODEL_ADAPTER` | yes | `anthropic`, `openai`, `gemini`, `bedrock`, `azure_openai`, `vertex` or `openai_compatible` | — |
| `AI_REVIEW_MODEL` | yes | The id of the model that reviews, as the provider names it. Bedrock: the model or inference profile id or ARN. Azure OpenAI: the deployment name | — |
| `AI_REVIEW_VERIFIER_MODEL` | no | The model that double-checks each finding before it is posted. Same provider | `AI_REVIEW_MODEL` |
| `AI_REVIEW_TRIAGE_MODEL` | no | The model that plans the review (one short call). A cheaper model works here | `AI_REVIEW_MODEL` |
| `AI_REVIEW_MODEL_API_KEY` | see the table in [step 5](#5-set-the-cicd-variables) | The provider's API key. Masked | — |
| `AI_REVIEW_MODEL_BASE_URL` | see [step 5](#5-set-the-cicd-variables) | The endpoint's URL. Required for `azure_openai` and `openai_compatible`. For the others it replaces the provider's public endpoint, for example with a company proxy | The provider's endpoint |
| `AI_REVIEW_MODEL_REGION` | `bedrock`, `vertex` | Bedrock: the AWS region, e.g. `eu-central-1`. Vertex AI: the location, e.g. `europe-west4`, or `global` | — |
| `AI_REVIEW_MODEL_PROJECT` | `vertex` | The Google Cloud project id | — |
| `AI_REVIEW_MODEL_CONTEXT_WINDOW` | `openai_compatible` | The served model's context window, in tokens, e.g. `131072`. The server must support tool calling | — |

A variable that does not apply to the chosen adapter stops the job with a message that names it, so a leftover
setting cannot be mistaken for an active one.

Bedrock, Vertex AI and Azure OpenAI without a key sign in with the cloud's own credentials, read from the
cloud's usual variables:

| Adapter | Credentials | How to give them in Tier 1 |
|---|---|---|
| `bedrock` | AWS | `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY` (masked), or a role of the runner's machine. The role needs only `bedrock:InvokeModel` and `bedrock:InvokeModelWithResponseStream` |
| `vertex` | Google Cloud | `GOOGLE_APPLICATION_CREDENTIALS` as a variable of type **File** holding a service account key or a workload identity federation configuration |
| `azure_openai` without `AI_REVIEW_MODEL_API_KEY` | Microsoft Entra ID | `AZURE_TENANT_ID`, `AZURE_CLIENT_ID` and `AZURE_CLIENT_SECRET` (masked), or a managed identity of the runner's machine |

**Limits**

| Variable | Value | Default |
|---|---|---|
| `AI_REVIEW_MAX_INPUT_TOKENS` | Input tokens one review may use; tokens served from the provider's prompt cache count a tenth. A review that reaches it posts what it found so far, marked partial | `300000` |
| `AI_REVIEW_MAX_OUTPUT_TOKENS` | Output tokens one review may use | `30000` |
| `AI_REVIEW_MAX_CONCURRENCY` | Model calls one review may make at the same time. Lower it if the provider limits your rate | `4` |
| `AI_REVIEW_MAX_WORKSPACE_MB` | Disk space for the review's copy of the repository, in MB | `1024` |

A review takes at most 30 minutes. A `timeout` of the AI review jobs below 33 minutes shortens it: the review
stops 3 minutes before the job's end.

**Other**

| Variable | Value | Default |
|---|---|---|
| `AI_REVIEW_PROJECT_FILE` | The name of the project settings file, relative to the repository root | `ai-review-rules.yaml` |
| `LOG_LEVEL` | How much the job log shows. `INFO`: a line per review step and per model call, with the tokens spent and the tools the model asked for ([example](#what-the-job-log-shows)). `WARNING` or `ERROR`: only the verdict and problems. `DEBUG`: also every HTTP request to GitLab and the model | `INFO` |
| `AI_REVIEW_SERVICE_URL` | Tier 2 only: the service's URL. When it is set the jobs ask the service instead of reviewing themselves, and ignore every model variable | — |

The AI review jobs set `GITLAB_URL` to your GitLab's address and `GIT_STRATEGY` to `none` themselves; do not
set them.

Every project that has the AI review jobs is reviewed. A project switches itself off with `enabled: false` in
its `ai-review-rules.yaml`.

#### What the job log shows

While it reviews, the job writes a line per step and a line per model call: what it read, what it found, which
tools the model asked for and how many tokens each call and each step spent. The last line is the verdict. For
example:

```
ai-review: reviewing !4 at 78788f34 with <model> (time limit 30m)
ai-review: prepare — 12 changed files, +340 -20 lines
ai-review: filter — 11 files for the model; left out: 1 lockfile
ai-review: triage call 1 — 4.2k input, 310 output; submits
ai-review: triage — 5 files to read closely, 6 trivial; 4.2k input, 310 output tokens
ai-review: review call 1 — 14.8k input, 120 output; asks for read_file x2, find_usages
ai-review: review call 2 — 16.1k input (14.6k cached), 95 output; asks for investigate
ai-review: investigate 1 call 1 — 3.2k input, 80 output; asks for grep
ai-review: investigate 1 call 2 — 4.0k input (3.1k cached), 140 output; submits
ai-review: review call 3 — 17.0k input (16.0k cached), 1.9k output; submits
ai-review: review — 6 possible findings (3 model calls, 1 investigation); 55.1k input (33.7k cached), 2.3k output tokens
ai-review: verify call 1 — 3.1k input, 420 output; submits
ai-review: verify — 4 confirmed, 2 rejected; 3.1k input, 420 output tokens
ai-review: replies call 1 — 2.2k input, 90 output; submits
ai-review: replies — 2 resolved threads: 1 accepted, 1 resolved without a reason; 2.2k input, 90 output tokens
ai-review: publish — 3 new threads, 1 accepted, 1 reopened (reason asked), summary updated
ai-review: done in 3m12s — 64.6k input (33.7k cached), 3.1k output tokens in all
ai-review: full_review — ❌ 1 blocking issue — pipeline failed
```

- **prepare**: the files the MR changes, or the changes since the last review (and how many files only the
  merged target branch changed: those are left out), and how many secret detection matches look like
  placeholders and are not raised.
- **filter**: the files the model sees; lock files, generated and minified files and the like are left out.
- **triage**: the files the model reads closely, and those it skips as trivial (documentation, formatting).
- **review**: the possible findings, the model calls, and the questions handed to helper investigations.
- **verify**: the possible findings confirmed or rejected by the double-check, and what became of earlier
  findings (still present, fixed, obsolete, placeholder).
- **replies**: the threads people resolved since the last review, and whether their reasons hold ([Disputing a
  finding](#disputing-a-finding)). Shown only when there are some.
- **publish**: the comment threads opened, and the earlier threads answered: fixed, obsolete, reappeared,
  placeholder, accepted, or reopened; then "summary updated", or "nothing open, so no summary note".
- **done**: the time and all tokens of the review. One token is about four characters of text.
- **call**: one request to the model: its tokens, and what the model asked for — tools by name, `submits`
  when it gave the step's answer. `cached`: the part of the input the provider served from its prompt cache.
  Every call of a step sends the step's first message again; a cached repeat costs a tenth (Anthropic) and
  counts a tenth against `AI_REVIEW_MAX_INPUT_TOKENS`.

The lines never contain code, the text of a finding, a tool's arguments or a secret. When the job reuses an
earlier verdict (the same commit was already checked), it reviews nothing and writes only the verdict. To see
only the verdict, set `LOG_LEVEL` to `WARNING`. In Tier 2 the service's log has the same lines, as JSON.

### Tier 2: the service

The service is configured in four places: its **secrets**, its **environment variables**, its **folders**, and
its **settings file**. Administrators change the settings file later through the service, without redeploying.

#### Secrets

| Name | Required | Value |
|---|---|---|
| `GITLAB_API_TOKEN` | yes | The bot user's token, scope `api` |
| `GITLAB_WEBHOOK_SECRET` | yes | A long random string (`openssl rand -hex 32`). The projects' webhooks send it with every comment, and the service checks it. `ai-review admin webhooks sync` writes it into the webhooks |
| `GITLAB_READ_TOKEN` | no | The bot user's token with scope `read_repository`, used only for cloning |
| `AI_REVIEW_MODEL_API_KEY` | depends on the provider | The provider's API key. Not for Bedrock, Vertex AI, or Azure OpenAI with Entra ID. The name is the one `model.connection.api_key_env` names in the settings file |

The service reads its secrets once, at start, from the store `secrets.provider` in the settings file names.
`ai-review secrets check` in the service's container does the same and prints each name with `ok` or the
problem, never a value.

| `secrets.provider` | Where each secret is read | How you put it there | Settings |
|---|---|---|---|
| `environment` | The environment variable of that name | Docker Compose: `service.env`. Helm: a Secret named in `existingSecret` | — |
| `kubernetes` | The file `<directory>/<name>` of a Kubernetes Secret mounted as a volume | Helm: a Secret named in `secretFiles.secretName`, mounted at `directory` | `directory`: where it is mounted, e.g. `/var/run/secrets/ai-review` |
| `vault` | The field `<name>` of a KV version 2 secret in Vault or OpenBao. Helm mounts the service account's token for Vault at `token_file` | `vault kv put <mount>/<path> GITLAB_API_TOKEN=… …` | `address`, `auth_method` (`kubernetes` or `jwt`), `auth_mount`, `role`, `token_file` (the pod's projected token), `mount`, `path`; optional `namespace`, `ca_file` |
| `aws` | The key `<name>` of the JSON object stored in an AWS Secrets Manager secret, read with the pod's or the instance's IAM role | `aws secretsmanager create-secret --secret-string file://<file>.json` | `region`, `secret_id`; optional `endpoint` (e.g. a VPC endpoint) |

With a store other than `environment`, a secret that is also set as an environment variable is refused, so
there is only ever one source. A store that does not answer is asked three times within about ten seconds;
then the service does not start. To use a rotated secret, change it in the store and restart the service.

#### Environment variables

| Variable | Required | Value | Default |
|---|---|---|---|
| `GITLAB_URL` | yes | Your GitLab's address, for example `https://gitlab.example.com` | — |
| `AI_REVIEW_ADMINS` | yes | GitLab usernames, comma-separated, of the service's administrators. Only they may run `ai-review admin`: change the service's settings, create the comment webhooks, list and retry reviews, and read the usage report (`ai-review admin report`: the number of reviews, blocked pipelines, findings and tokens of a period) | — |
| `AI_REVIEW_DEFAULTS_FILE` | yes | The path of the settings file inside the container. The Helm chart and the Compose bundle set it to `/seed/defaults.yaml` | — |
| `AI_REVIEW_MODEL_BASE_URL` | `azure_openai`, `openai_compatible` | The endpoint's URL | — |
| `AI_REVIEW_MODEL_PROJECT` | `vertex` | The Google Cloud project id | — |
| `AI_REVIEW_OIDC_ISSUER` | no | GitLab's external address, if the service reaches GitLab at a different one. CI jobs sign their ID tokens with the external address | `GITLAB_URL` |
| `AI_REVIEW_OIDC_AUDIENCE` | no | The audience of the CI jobs' ID tokens. The AI review jobs ask for `ai-review` | `ai-review` |
| `AI_REVIEW_PROJECT_FILE` | no | The name of the project settings file | `ai-review-rules.yaml` |
| `AI_REVIEW_DATA_DIR` | no | The folder of the persistent volume | `/data` |
| `AI_REVIEW_WORK_DIR` | no | The scratch folder for the reviews' copies of repositories | `/work` |
| `LOG_LEVEL` | no | `DEBUG`, `INFO`, `WARNING` or `ERROR`. The log is one JSON object per line. `INFO` includes a line per review step and per model call, with the tokens spent; `DEBUG` adds every HTTP request to GitLab and the model | `INFO` |
| `PORT` | no | The port the service listens on inside the container | `8080` |

Docker Compose: in `service.env`. Helm: `gitlabUrl`, `admins` and `logLevel` in the values file; any other
variable in `extraEnv`.

#### Folders

| Path | What is there | Kind |
|---|---|---|
| `/data` | The database (`ai-review.db`), the settings revisions (`config/revisions/<number>.yaml`) and daily backups (`backups/`) | Persistent volume, block storage (not NFS), about 2 GiB |
| `/work` | One folder per running review with its copy of the repository; deleted when the review ends | Scratch, about 6 GiB |
| `/tmp` | Temporary files | Small, in memory |
| `/seed/defaults.yaml` | The settings file you give the service | Read-only |

The root filesystem is read-only; only these folders are writable. The Helm chart and the Compose bundle set
them up.

#### The settings file

The service's settings are one YAML file, called `defaults.yaml` because it holds the defaults every project
starts from. Every setting must be present. There is no default model, so the file is written for each
installation.

##### Write the file

`ai-review config init` writes the file from the template in the image. It adds the model section for the
adapter you name and the hosts that adapter needs in `network.allowed_hosts`, checks the result, and never
overwrites an existing file:

```sh
docker run --rm -v "$PWD:/out" --user "$(id -u):$(id -g)" <reviewer image>:<image tag> \
  ai-review config init --adapter <adapter> --model <model id> --output /out/defaults.yaml
```

| Option | Required | Value |
|---|---|---|
| `--adapter` | yes | `anthropic`, `openai`, `gemini`, `bedrock`, `azure_openai`, `vertex` or `openai_compatible` |
| `--model` | yes | The model id, as the provider names it |
| `--verifier-model` | no | The model that double-checks findings. Default: `--model` |
| `--region` | `bedrock`, `vertex` | Bedrock: the AWS region. Vertex AI: the location, e.g. `europe-west4` or `global` |
| `--endpoint-host` | `azure_openai`, `openai_compatible` | The host name of the endpoint, e.g. `myresource.openai.azure.com` |
| `--context-window` | `openai_compatible` | The served model's context window, in tokens |
| `--output` | no | The file to write. Without it the file is printed |

Then change any value you like and check the file:

```sh
docker run --rm -v "$PWD:/w" -w /w <reviewer image>:<image tag> ai-review config validate defaults.yaml
```

The service reads the file from `AI_REVIEW_DEFAULTS_FILE` (Helm: `seedDefaults`; Compose: `defaults.yaml` next to
`compose.yaml`) at its first start and whenever the file changes. Between those, change settings with
[`ai-review admin configuration set`](#change-settings-without-redeploying).

##### Every setting

**`version`**: always `1`.

**`model`**: the one model of the installation.

| Setting | Value |
|---|---|
| `model.adapter` | `anthropic`, `openai`, `gemini`, `bedrock`, `azure_openai`, `vertex` or `openai_compatible` |
| `model.model` | The id of the model that reviews |
| `model.verifier_model` | The model that double-checks each finding. Same provider; may be the same model |
| `model.triage_model` | Optional: the model that plans the review. Default: `model.model` |
| `model.max_concurrency_per_review` | Model calls one review may make at the same time, e.g. `4` |
| `model.context_window_tokens` | Optional: the model's context window in tokens. Default `128000` (for `openai_compatible` see below) |
| `model.max_output_tokens` | Optional: the most tokens the model writes in one answer. Default `16384` |
| `model.connection` | How to reach the provider; depends on the adapter (next table) |

The connection settings never hold a secret. Settings ending in `_env` name the environment variable that holds
the value; `config init` uses the same names as Tier 1.

| Adapter | `model.connection` |
|---|---|
| `anthropic`, `openai`, `gemini` | `api_key_env`: the variable with the API key. Optional `base_url`: replaces the provider's endpoint |
| `bedrock` | `region`: the AWS region. Optional `base_url`. Credentials come from AWS's usual sources: a role of the pod or machine, or `AWS_*` variables |
| `azure_openai` | `endpoint_env`: the variable with the endpoint URL. Optional `api_key_env`; without it, Microsoft Entra ID is used. Optional `entra_scope`: the token scope, default `https://cognitiveservices.azure.com/.default` |
| `vertex` | `project_env`: the variable with the Google Cloud project id. `location`: e.g. `europe-west4` or `global`. Optional `base_url`. Credentials come from Google's usual sources |
| `openai_compatible` | `base_url_env`: the variable with the server's URL. Optional `api_key_env`. `capabilities: { tool_calling: true, context_window_tokens: <n> }`: the server must support tool calling |

**`network.allowed_hosts`**: the hosts the service may call besides GitLab: the model endpoint, and for Bedrock
and Vertex AI their sign-in hosts. The service refuses a model URL whose host is not listed. Use the same list
for your firewall or egress proxy (see [Network](#network)).

**`projects.enabled_by_default`**: `false`: a project is reviewed only after it sets `enabled: true` in its
`ai-review-rules.yaml`. `true`: every project is reviewed unless it sets `enabled: false`.

**`budget`**: token and time limits.

| Setting | Meaning | Template |
|---|---|---|
| `budget.per_review.max_input_tokens` | Input tokens one review may use; tokens served from the provider's prompt cache count a tenth. A review that reaches it posts what it found, marked partial | `300000` |
| `budget.per_review.max_output_tokens` | Output tokens one review may use | `30000` |
| `budget.per_review.timeout_min` | Minutes one review may take | `30` |
| `budget.per_question.max_input_tokens` | Input tokens one answer to `/ai-review ask` may use | `200000` |
| `budget.per_question.max_output_tokens` | Output tokens of one answer | `10000` |
| `budget.per_question.timeout_min` | Minutes one answer may take | `5` |
| `budget.daily.max_input_tokens` | Input tokens of all reviews and answers in one day. When it is used up, new reviews wait for the next day | `10000000` |
| `budget.daily.max_output_tokens` | Output tokens of one day | `1000000` |
| `budget.daily.resets_at` | When the day starts, in UTC, quoted: `"HH:MMZ"` | `"00:00Z"` |

**`concurrency`** and **`review_process`**: how much runs at the same time.

| Setting | Meaning | Template |
|---|---|---|
| `concurrency.max_reviews` | Reviews at the same time; more wait in a queue. Each one adds about 0.7 GiB of memory (see [Sizing](#sizing)) | `5` |
| `concurrency.max_questions` | Answers to `/ai-review ask` at the same time | `2` |
| `review_process.max_memory_mb` | Memory of one review. A review that needs more is stopped and reported | `1024` |
| `review_process.max_workspace_mb` | Disk space of one review's copy of the repository | `1024` |

**`retention`**: how long the service keeps its records. The reviews themselves stay in GitLab.

| Setting | Meaning | Template |
|---|---|---|
| `retention.review_details_days` | Findings, the model conversations and answers | `90` |
| `retention.review_records_days` | One line per review and the daily token totals, used by reports | `400` |
| `retention.backups_kept` | Daily copies of the database in `/data/backups` | `2` |

**`triggers`**, **`review`**, **`gate`** and **`ignore`**: the defaults for every project. A project changes them
in its `ai-review-rules.yaml`; their meaning is described there (see [Every project
setting](#every-project-setting)).

**`secrets`**: where the service reads its secrets (see [Secrets](#secrets)).

#### Change settings without redeploying

The service keeps every version of its settings as a numbered **revision**. Administrators change them with the
admin command (see [Administer the service](#administer-the-service)):

```sh
ai-review admin configuration get --output defaults.yaml    # the first line names the revision
# edit defaults.yaml
ai-review config validate defaults.yaml
ai-review admin configuration set defaults.yaml --wait      # checked, then the service restarts with it
ai-review admin configuration revisions                     # the history
```

`set` refuses the file if someone changed the settings after your `get`, so no change is lost. The service
checks the new settings, including its secrets and the model's variables, and restarts with them. Reviews that
are running finish their current step and continue after the restart. If the service cannot start with the new
settings, it goes back to the previous revision, and `set --wait` says why.

Choose one way to change settings. With Helm, changing `defaults.yaml` and running `helm upgrade` with
`--set-file seedDefaults=defaults.yaml` also works; with Docker Compose, so does changing `defaults.yaml` next to
`compose.yaml` and running `docker compose up -d`. A changed file replaces whatever was set through the admin
command.

#### Administer the service

Administrators run `ai-review admin` from their own machine, with the image or a local install. It needs:

| Variable | Value |
|---|---|
| `GITLAB_URL` | Your GitLab's address |
| `GITLAB_TOKEN` | The administrator's own personal access token: scope `read_user`; scope `api` and the Maintainer role for `webhooks sync` |
| `AI_REVIEW_SERVICE_URL` | The service's address |
| `GITLAB_WEBHOOK_SECRET` | Only for `webhooks sync`: the same secret the service has |

The administrator's GitLab username must be in the service's `AI_REVIEW_ADMINS`. For example, with the image:

```sh
docker run --rm --env-file admin.env -v "$PWD:/w" -w /w --user "$(id -u):$(id -g)" \
  <reviewer image>:<image tag> ai-review admin configuration get --output defaults.yaml
```

`admin.env` holds the variables above, one `NAME=value` per line; keep it private.

### Project settings: `ai-review-rules.yaml`

Each project can have the file `ai-review-rules.yaml` in its repository root. It works the same in both tiers:
the Tier 1 job and the Tier 2 service read it from the MR's **target branch**, so an MR cannot change its own
review. Two settings only matter in Tier 2, which has comment commands and reviews forks: `triggers.forks` and
`review.questions`. Every setting is optional; a setting that is not
in the file keeps the installation's value. Check a file with `ai-review config validate ai-review-rules.yaml`.

An example:

```yaml
version: 1

enabled: true                        # false: this file's project is not reviewed
external_processing: allowed         # forbidden: the code may not leave the company; never reviewed

triggers:
  pipeline: every_push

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
| `version` | `1` | `1` | The file's format version |
| `enabled` | `true`, `false` | Tier 1: `true`. Tier 2: `projects.enabled_by_default` | Whether the project is reviewed |
| `external_processing` | `allowed`, `forbidden` | `allowed` | `forbidden`: the code may not be sent outside the company; the project is never reviewed |
| `triggers.pipeline` | `every_push`, `until_clear`, `off` | `every_push` | `every_push`: every pipeline reviews the commits since the last finished review. `until_clear`: the first pipeline is reviewed, later ones only while the gate is blocked (fewer tokens, but commits after a passed gate are reviewed only on request). `off`: pipelines never review; only manual requests do |
| `triggers.review_drafts` | `true`, `false` | `false` | `false`: the job fails on a draft MR and asks to mark it ready (marking ready does not start a pipeline, so otherwise the MR could be merged unreviewed) |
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
| `components` | list | — | The parts of the repository and what depends on what. The reviewer then checks the parts an MR affects. Each item: `name` (one word, unique), `paths` (file patterns, at least one), `depends_on` (names of the parts it uses) |
| `instructions` | text, at most 20000 characters | — | Your team's rules, in plain language. The review reports a breach of a rule as a finding, even when it is not a bug, and the double-check judges such a finding by the same rule. Give each rule a short id (for example `SEC-1`): the finding shows it instead of a category |
| `ignore` | list of file patterns | `["**/*.lock", "**/generated/**"]` | Files never reviewed. The project's list replaces the installation's |

File patterns use `*` for any characters within a folder name and `**` for any number of folders, for example
`services/**/*.py`.

#### Common tasks

| Task | How |
|---|---|
| Never fail the pipeline, only comment | `gate.mode: advisory` |
| Block on `critical` findings only | `gate.fail_on: critical` |
| Stop reviewing pushes once the gate passes | `triggers.pipeline: until_clear` (fewer tokens) |
| Stop AI reviews of your project now | `enabled: false` |
| The code must not leave the company | `external_processing: forbidden` |
| Add a team rule | A line in `instructions` |
| Skip one MR | The MR label `ai-review::skip` |
| Accept a finding (wrong, or a risk you accept) | Reply why in its thread, resolve the thread, then rerun the pipeline ([Disputing a finding](#disputing-a-finding)) |
| A review now, without waiting for a pipeline | The manual job "ai-review: review now", or the comment `/ai-review` (Tier 2). Neither blocks |

For operators:

| Task | Tier 1 | Tier 2 |
|---|---|---|
| Use another model of the same provider | Change `AI_REVIEW_MODEL` | `model.model`, then `ai-review admin configuration set` |
| Use another provider | Change `AI_REVIEW_MODEL_ADAPTER`, `AI_REVIEW_MODEL` and the provider's variables | Add the new key to the secrets and restart; then change `model` and `network.allowed_hosts` and `configuration set` |
| Allow larger reviews | `AI_REVIEW_MAX_INPUT_TOKENS`. A review takes at most 30 minutes; a `timeout` of the AI review jobs below 33 minutes shortens it | `budget.per_review` |
| Limit the spending per day | The provider's spend limit | `budget.daily` |
| More reviews at the same time | The runner's `limit` | `concurrency.max_reviews`, with more memory for the container |
| The provider limits your rate | Lower `AI_REVIEW_MAX_CONCURRENCY`, or the runner's `limit` | Lower `model.max_concurrency_per_review` or `concurrency.max_reviews` |
| Rotate a secret | Change the CI/CD variable | Change it in the secret store, restart the service |

## Using it in a merge request

**When it reviews.** The first pipeline of an MR that is ready gets a full review. If a blocking finding is
open, the gate is **blocked** and the `ai-review` job fails the pipeline. Every later pipeline reviews again:
it checks the open findings and reviews the new commits, until no blocking finding is left and the gate is
**clear**. Such a re-review reads only what changed since the last review — not the whole MR again — plus,
for each open finding, the MR's change around it; the model fetches any other code it needs. Files that
changed only because the target branch was merged into the MR are left out. After a rebase or force-push the
last reviewed commit is gone, so the MR gets a full review. When a review is partial because the MR is too
large to read whole, the files it could not read closely are remembered in the review's state, and the next
review reads them with their whole change — also a rerun or "review now" without new commits.

**What blocks.** A finding at or above `gate.fail_on` (default `high`) that is open. A finding stops
blocking when the reviewer sees the problem is gone and resolves its thread ("✅ Fixed in …"), when the
reviewer accepts the reason a person gave for resolving its thread, or when a person deletes the thread.
Whether open threads also prevent the merge is the project's own GitLab setting **All threads must be
resolved**.

**Threads are updated, never repeated.** A finding keeps its thread from one review to the next. The reviewer
resolves threads of fixed findings and closes threads whose code was deleted ("No longer applies"). It reopens
a thread a person resolved only as [Disputing a finding](#disputing-a-finding) describes.

**The summary note** is there only while an issue is open, of any severity. It holds a table of the open
issues (severity, where, issue) and, under it, each issue explained in two or three sentences. A fixed or
accepted issue leaves the table; when none is left, the note is deleted. It also stays to warn when a
review was partial or ran without Secret Detection. What the MR changes is the MR's description, so the
note does not repeat it. While nothing is open, the reviewer keeps its state (the last reviewed commit,
the gate and every finding it has seen) in a draft note of the bot user: GitLab shows a draft only to its
author, so nobody else sees it, and the next pipeline still reviews only what is new.

#### Disputing a finding

If a finding is wrong, or a risk your team accepts, reply in its thread why it needs no fix, then resolve the
thread and rerun the pipeline. The next review reads your reply, the finding and the code around it, together
with your team rules:

- **The reason holds:** the finding is accepted and never raised again in this MR. The reviewer replies
  "👍 Accepted: …" and the thread stays resolved.
- **The reason does not hold:** the reviewer reopens the thread once and replies why ("↩️ Reopened: the reason
  given does not hold. …"). The finding stays open. If you still disagree, resolve the thread again: the
  finding is then accepted, and the reviewer does not argue a second time.
- **No reply:** the reviewer reopens the thread and asks for the reason. This happens each time the thread is
  resolved without a reply.

A reason that holds says why the problem is not real (the value is test data, the path cannot be reached), where
it is handled instead, or that it is a trade-off your team rules allow. "Later" or "not important" does not hold
for a critical or high finding. Judging the replies is one small model call per review, made only when a
person resolved a thread with a reply. Deleting a thread accepts its finding at once: there is nothing left to
reopen.

**Secrets that are test data.** GitLab Secret Detection reports any value that has the shape of a key. The
reviewer raises no finding for a value that looks like a placeholder: it contains a word such as `EXAMPLE`,
`FAKE`, `DUMMY` or `TEST`, it has a run of six sequential or repeated characters (`ABCDEF`, `123456`,
`XXXXXX`) or a pattern repeated three times (`SECRETSECRETSECRET`), or its line says so outside the value
(`# a fake token`, `placeholder`, `not a real key`). The job log counts them ("placeholder secrets not raised:
2"); the MR does not list them. A real key named like that is still in the Git history: rotate it.

**Draft MRs** are not reviewed unless the project sets `triggers.review_drafts: true`. The job fails on a draft
with a message; mark the MR ready, then rerun the pipeline.

**MRs from forks.** A fork's pipeline runs the fork's own CI file, so the reviewer cannot gate it: fork reviews
never block. Tier 1 does not review fork MRs. In Tier 2 a member with the Developer role comments `/ai-review`.

**Reviews on request.** They never block and never change the gate:

| How | What it does | Tier |
|---|---|---|
| The manual job **ai-review: review now** | Checks the open findings and reviews the commits since the last review | 1 and 2 |
| The comment `/ai-review` | The same | 2 |
| The comment `/ai-review full` | Reviews the whole MR again | 2 |
| The comment `/ai-review retry` | Continues the last failed or partial review where it stopped | 2 |
| The comment `/ai-review ask <question>` | Answers the question from the MR's code and review, under the comment | 2 |

Comment commands need the Developer role or higher in the project.

**What the gate cannot enforce.** The review job is part of the MR's own pipeline, which is defined by the CI
file on the MR's branch. Anyone who can push a branch can remove the job there or add the label
`ai-review::skip`. This holds for every CI check in GitLab Free: the gate protects against mistakes, not against
someone who wants to bypass it. To enforce it, keep the CI configuration in a separate, protected project, or use
GitLab Ultimate's pipeline execution policies.

## When something goes wrong

A problem of the reviewer itself never fails the pipeline: the job ends with exit code 2, which the AI review job
allows, so the pipeline passes with a warning and the gate stays as it was. The next pipeline, or **Retry** on
the job, asks again.

### Messages in the MR and the job log

| Message starts with | What happened | What to do |
|---|---|---|
| ❌ … blocking issue … pipeline failed | Blocking findings are open | Fix them and push, or reply why in the threads you dispute, resolve them and rerun the pipeline |
| 💬 Findings posted; none blocks | Findings were posted, none blocks | Read the threads; fix them, or reply why and resolve them |
| ✅ No findings at or above … | Nothing important found | Nothing |
| 💬 Advisory review | A review that never blocks: `gate.mode: advisory`, a fork MR, or a review on request | Read the threads |
| ◐ Partial review: the … limit was reached | The review used its token or time limit; what it found so far is posted, and the message lists what it did not read | Tier 2: `/ai-review retry`. Tier 1: run the manual job. Or raise the limit |
| ◐ Partial review: the merge request is too large | The change does not fit the model at once; the riskiest parts were reviewed | Split the MR, or use a model with a larger context window |
| ⚠️ AI review could not finish: the model provider … was unavailable | The provider failed four times in a row | Retry later: Retry on the job, or `/ai-review retry` (Tier 2) |
| ⚠️ … kept rate-limiting it | The provider limited the request rate for too long | Retry later; operators lower the concurrency settings |
| ⚠️ … the account's quota … is used up | The provider account's quota or spend limit is reached | Operators raise it at the provider, then retry |
| ⚠️ AI review is misconfigured: … rejected the credentials | The model key is wrong, the model is not enabled for the account, or GitLab rejected the bot's token | Operators fix the key, the role or the model access, then retry |
| ⏸ AI review not started: today's token budget is used up | Tier 2: the daily budget is used up | Ask again after the reset time it names, or operators raise `budget.daily` |
| ⚠️ AI review not run: ai-review-rules.yaml line … | The project settings file has an error; the message names the line and the setting | Fix the file on the target branch, then rerun the pipeline |
| ⚠️ AI review not run: the secret_detection report … | Secret Detection ran but its report cannot be read (expired, too large, not JSON); the code is not sent unscanned | Rerun the pipeline, so Secret Detection runs again |
| ⚠️ AI review could not finish: GitLab did not answer | GitLab did not answer while cloning or posting | Retry the job. Comments are never posted twice |
| ⚠️ AI review failed with an internal error … (reference …) | A defect in the reviewer | Retry. If it happens again, give the reference to the operators; it finds the error in the log |
| ⚠️ … the model's answer did not have the required format | The model kept answering in a wrong format, or refused | Retry. If it repeats, operators try another model |
| ⚠️ AI review stopped …: its process crashed / exceeded its memory limit | Tier 2: that review stopped; other reviews go on | `/ai-review retry`. If it repeats, operators raise `review_process.max_memory_mb` and the container's memory |
| ⚠️ … the repository is larger than its workspace limit | The repository does not fit the review's disk space | Operators raise `AI_REVIEW_MAX_WORKSPACE_MB` (Tier 1) or `review_process.max_workspace_mb` (Tier 2) |
| ⚠️ AI review stopped 2 minutes before the CI job's time limit | Tier 1: the job stopped itself so a timeout cannot fail the pipeline | Rerun, or raise `timeout` in the AI review jobs |
| AI review service is unreachable | Tier 2: the CI job could not reach the service | Retry when the service is back; operators check `/readyz` |
| AI review is still running | Tier 2: the job's time ran out, the review goes on in the service | When the review has finished (its threads and summary note appear, or none when nothing is open), Retry the job to apply it |
| This MR is a draft | Drafts are not reviewed | Mark it ready, rerun the pipeline |
| AI review skipped: this MR has the label ai-review::skip | The label skips the review; the gate does not change | Remove the label to review again |
| AI review is not enabled / not allowed for this project | `enabled: false`, or `external_processing: forbidden` (Tier 2 also: not enabled by default) | Change `ai-review-rules.yaml` on the target branch if you want reviews |
| AI review does not run in pipelines of this project | `triggers.pipeline: off` | Run the manual job, or comment `/ai-review` (Tier 2) |
| AI review already passed for this MR | `triggers.pipeline: until_clear` and the gate is clear; new commits are reviewed on request | Run the manual job, or comment `/ai-review` (Tier 2) |
| This commit was already checked | A rerun without new commits; the earlier outcome counts | Push a fix, or reply why in the threads you dispute, resolve them and rerun |
| This pipeline is not for the MR's latest commit | A newer commit's pipeline decides | Nothing |
| MRs from forks are reviewed on request / are not reviewed | A fork MR (see [Using it in a merge request](#using-it-in-a-merge-request)) | A member comments `/ai-review` (Tier 2) |
| Only members … with the Developer role … can use the commands | A comment command from someone without the Developer role | A project member comments instead |
| Unknown `ai-review` command / Nothing to retry / already running / This MR changed | A comment command that cannot run now; the message lists the commands | As the message says |
| ⚠️ The AI could not answer this question | A question could not be answered; the reason is given | Ask again later; give the reference to the operators if it repeats |

Messages never contain secrets, code or internal error details. The reference in a message finds the full
error in the job log (Tier 1) or the service log (Tier 2).

### Installation problems

| Symptom | Cause and fix |
|---|---|
| `AI_REVIEW_MODEL_ADAPTER is not set` or `AI_REVIEW_MODEL is not set` in the job log | Tier 1 has no default model: set the [CI/CD variables](#5-set-the-cicd-variables). Check they are not **Protected** |
| `AI_REVIEW_MODEL_… is not set (needed by the … adapter)` | The chosen adapter needs that variable (see the table in [step 5](#5-set-the-cicd-variables)) |
| `AI_REVIEW_MODEL_… does not apply to the … adapter` | Delete that variable, or set the adapter it belongs to |
| `GITLAB_API_TOKEN is not set` | The variable is missing, or **Protected** while the MR's branch is not |
| The job says the service is unreachable | Tier 2: `AI_REVIEW_SERVICE_URL` is wrong, or the runner cannot reach the service |
| The service exits at once with `sandbox: runs as root` or `runs with group root` | Run the container as user and group 10001 |
| `sandbox: has Linux capabilities` | Drop all capabilities; never run it privileged |
| `sandbox: may gain privileges` | Set `allowPrivilegeEscalation: false` (Kubernetes) or `no-new-privileges` (Docker) |
| `sandbox: runs without seccomp` | Use the default seccomp profile (`RuntimeDefault`) |
| `sandbox: its root filesystem is writable` | Make the root filesystem read-only and mount `/tmp`, `/work` and `/data` |
| `AI_REVIEW_DEFAULTS_FILE is not set` or `'model' is required` | Tier 2: the settings file is missing or has no model. Write it with `ai-review config init` and give it to the service |
| `… points to …, which is not in network.allowed_hosts` | Tier 2: add the model endpoint's host to `network.allowed_hosts` |
| `secrets (…): <name> …` when the service starts | A secret is missing, cannot be read, or is set twice. Run `ai-review secrets check` in the container |
| `docker compose up` fails with `failed to bind host port 127.0.0.1:8080/tcp: address already in use` | Tier 2 with Docker Compose: another program on the machine listens on port 8080, for example a GitLab installed on the same machine. Choose a free port, for example `export AI_REVIEW_HOST_PORT=8090`, run `docker compose up -d` again, and point the reverse proxy at `127.0.0.1:8090`. Keep the variable exported for every `docker compose` command in the folder. The failed start left only an empty network and volumes, which the next start reuses |
| `/readyz` answers 503 | The service is starting or stopping; its log says which |
| CI jobs get 401 from the service: `The ID token was not issued by …` | The service checks ID tokens against `GITLAB_URL`. If it reaches GitLab at another address than GitLab's own (`external_url`), for example an IP address in WSL, set `AI_REVIEW_OIDC_ISSUER` to GitLab's own address: `curl <GITLAB_URL>/.well-known/openid-configuration` prints it as `issuer` |
| `/ai-review` comments do nothing | The project has no webhook (`ai-review admin webhooks sync`), or GitLab may not call private addresses (see [Tier 2, step 13](#tier-2-step-13-forward-comments-to-the-service)) |
| `ai-review config validate` lists problems | Each line names the file, the line and the setting. A value that looks like a secret is refused: put the secret in an environment variable and name it in an `_env` setting |

## Command reference

The image contains the command `ai-review`. It has no entrypoint, so a command always starts with `ai-review`,
for example `docker run --rm <reviewer image>:<image tag> ai-review --help`. `--help` after any command lists its options.

| Command | What it does |
|---|---|
| `ai-review ci-template [--image <reviewer image>:<image tag>]` | Prints the AI review jobs for your project's `.gitlab-ci.yml`, with the image filled in |
| `ai-review deploy-files compose\|helm --output <folder>` | Tier 2: writes the Docker Compose bundle or the Helm chart into a new or empty folder |
| `ai-review ci [--on-demand]` | What the AI review jobs run. Reviews in the job (Tier 1), or asks the service when `AI_REVIEW_SERVICE_URL` is set (Tier 2). `--on-demand`: a review that never blocks |
| `ai-review run` | Tier 1: reviews an MR. In a CI job every option has its default from GitLab's variables. Options: `--project <id or path>`, `--mr <number>`, `--sha <commit>`, `--on-demand`, `--dry-run` (print the review instead of posting it), `--job-timeout <seconds>`, `--pipeline <id>` (whose Secret Detection and other analyser reports to read) |
| `ai-review submit` | Tier 2: asks the service for a review. Options: `--project`, `--mr`, `--sha`, `--on-demand`, `--full` (with `--on-demand`: the whole MR), `--wait`, `--job-timeout` |
| `ai-review config validate <file> [--kind defaults\|project]` | Checks a settings file or a project settings file without contacting anything |
| `ai-review config init` | Writes the Tier 2 settings file (see [Write the file](#write-the-file)) |
| `ai-review config show` | Prints the settings a review gets. Settings come from `--defaults <file>` or `AI_REVIEW_DEFAULTS_FILE` (Tier 2), else from the Tier 1 variables. Add a project with `--project-file <file>`, or read an MR from GitLab with `--project <path> --mr <number>` (needs `GITLAB_URL` and `GITLAB_API_TOKEN`). `--label <label>` and `--full` show the effect of a label or of `/ai-review full` |
| `ai-review admin configuration get [--output <file>]` | Tier 2: the active settings file |
| `ai-review admin configuration set <file> [--wait]` | Tier 2: replaces the settings; `--wait` waits until the service runs with them or refused them |
| `ai-review admin configuration revisions` | Tier 2: every revision, newest first |
| `ai-review admin configuration revision <number>` | Tier 2: one revision |
| `ai-review admin webhooks sync [--group <group>] [--dry-run]` | Tier 2: adds the comment webhook to every enabled project |
| `ai-review admin report --from <YYYY-MM-DD> --to <YYYY-MM-DD> [--project <id>]` | Tier 2: reviews, gate checks, findings and tokens of a period, as JSON |
| `ai-review serve` | Tier 2: runs the service. It refuses to start outside a hardened container |
| `ai-review secrets check` | Tier 2: loads every secret the service needs and prints each name with `ok` or its problem |

Exit codes: `0` passed or done, `1` blocked (or an invalid file, or a refused change), `2` a problem of the
environment, the network or the reviewer itself.

## API reference (Tier 2)

The service's REST API is under `/v1`. The full description is the OpenAPI document `openapi.json` in this
repository; a running service serves it at `/v1/openapi.json`. `/healthz` answers while the service runs and
`/readyz` once it can work. Errors are returned as problem details (`application/problem+json`).

| Method | Path | What it does | Who may call it |
|---|---|---|---|
| POST | `/v1/projects/{project_id}/merge-requests/{mr_iid}/gate-checks` | A pipeline's review: pass, block, or review first | A CI job, with its ID token |
| GET | `/v1/gate-checks/{check_id}` | The outcome of a gate check; `?wait=` waits up to 60 seconds | The CI job of that MR, or an administrator |
| GET | `/v1/projects/{project_id}/merge-requests/{mr_iid}/gate` | The MR's gate | The CI job of that MR, or an administrator |
| POST | `/v1/reviews` | A review on request; never blocks | The CI job of that MR, or an administrator |
| GET | `/v1/reviews` | Reviews, newest first | An administrator |
| GET | `/v1/reviews/{review_id}` | One review; `?wait=` waits up to 60 seconds | The CI job of that MR, or an administrator |
| POST | `/v1/reviews/{review_id}/attempts` | Retry a review where it stopped | An administrator |
| POST | `/v1/gitlab-events` | GitLab's webhook for comments | GitLab, with the webhook secret |
| GET | `/v1/configuration` | The active settings file | An administrator |
| PUT | `/v1/configuration` | Replace the settings; the service restarts with them | An administrator |
| GET | `/v1/configuration/revisions` | Every revision, newest first | An administrator |
| GET | `/v1/configuration/revisions/{number}` | One revision; `?wait=` until it is active or refused | An administrator |
| GET | `/v1/report` | Reviews, gate checks, findings and tokens of a period | An administrator |

A CI job authenticates with its GitLab ID token (`Authorization: Bearer`, audience `ai-review`). An
administrator authenticates with their own GitLab token (`Authorization: Bearer`) and must be listed in
`AI_REVIEW_ADMINS`.

## Security, sizing and network

### Security baseline (Tier 2)

The service checks the first five points itself and refuses to start without them.

- [ ] Runs as user and group 10001, never as root.
- [ ] Never privileged; no privilege escalation.
- [ ] All Linux capabilities dropped, none added.
- [ ] The default seccomp profile.
- [ ] Read-only root filesystem; writable only `/data`, `/work` and `/tmp`.
- [ ] No host network, PID or IPC namespace; no host paths, Docker socket or devices mounted.
- [ ] Kubernetes: no service account token for the Kubernetes API mounted, no RBAC role. With Vault, only a
  short-lived token for Vault's audience is mounted.
- [ ] The image pinned by the digest that was scanned.
- [ ] Inbound: only HTTPS through the ingress or reverse proxy, which ends TLS.
- [ ] Outbound: everything blocked except DNS, GitLab and the hosts in `network.allowed_hosts`, enforced by the
  platform (network policy, egress proxy or firewall).
- [ ] CPU, memory and storage requests and limits set.
- [ ] Exactly one replica.

### Sizing

Estimates for MRs of up to about 120 files and repositories up to about 400 MB. A review mostly waits for the
model, so it needs little CPU.

Tier 2, the service container, with 5 reviews and 2 questions at the same time:

| Resource | Estimate | Request | Limit |
|---|---|---|---|
| Memory | about 3.2 GB | 5 GiB | 6.5 GiB |
| CPU | about 1 CPU, 2 at peaks | 1.5 CPU | 4 CPU |
| `/work` | about 2.7 GB | 6 GiB | 8 GiB |
| `/data` | about 1 GB | 2 GiB | — |
| `/tmp` | small | 64 MiB in memory | — |

Tier 1, one review job:

| Resource | Estimate | Request | Limit |
|---|---|---|---|
| Memory | about 450 MB | 700 MiB | 1 GiB |
| CPU | about 0.15 CPU, 1 at peaks | 0.25 CPU | 2 CPU |
| Disk | about 500 MB | 1 GiB | 1 GiB |

Each additional review at the same time (Tier 2) needs about 0.7 GiB more memory and 1.2 GiB more in `/work`.
For repositories much larger than 400 MB, raise the workspace limit and `/work`. Keeping records longer than 90
days adds about 100 MB to `/data` per month at 10 reviews a day.

### Network

The reviewer calls only GitLab and the model provider. For a firewall or an egress proxy, the provider's hosts:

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

## Building the reviewer image

This section is for whoever builds the reviewer image from its source code and deploys the service with the
`make` targets of the source. Paths are relative to the root of the source code. People who install the
reviewer from a delivered image do not need it.

### What is where

| Path | What it is |
|---|---|
| `Dockerfile` | The reviewer image. Target `runtime` is the image to deliver |
| `ai_review/ci_jobs.yml` | The AI review jobs that `ai-review ci-template` prints |
| `deploy/helm/ai-review/` | The Helm chart; `values.yaml` describes every value. Shipped in the image (`ai-review deploy-files helm`) |
| `deploy/compose/` | The Docker Compose bundle: `compose.yaml`, `service.env.example`, `Caddyfile.example`. Shipped in the image (`ai-review deploy-files compose`) |
| `deploy/aws/README.md` | Notes for AWS |
| `ai-review-rules.yaml` | The source's own project settings, used when its own merge requests are reviewed |
| `openapi.json` | The service's API description |
| `Makefile`, `.env.example` | Build and deploy commands and their parameters (below) |
| `ci/image-ci.sh` | The image build and scan of the source's own pipeline |

### Build and push the image

You need Docker (on Windows, Docker in a WSL distribution) and GNU `make`. In the root of the source code:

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
   `IMAGE_REGISTRY/IMAGE_NAME:IMAGE_TAG`. At the end the output names both images, for example:

   ```
   built ai-review:1.0.0
   pushed registry.example.com/platform/ai-review:1.0.0
   ```

That pushed name is the `<reviewer image>:<image tag>` the rest of this README uses. To build a different
image tag once, give it on the command line: `make image image-scan image-push IMAGE_TAG=<image tag>`.

### make targets

`make help` lists the targets. Each target takes its parameters from the file `.env.local` in the root of the
source code. Create it from the template (`cp .env.example .env.local`) and fill in what the targets you use
need. It is ignored by Git and holds no secrets: the targets read secrets from the files it names. A value on the
command line wins over the file (`make image IMAGE_TAG=dev`), and the file wins over environment variables. A
target stops and names any parameter it needs that is missing. On Windows, the Docker targets run in the WSL
distribution `WSL_DISTRO`, and paths in `.env.local` are paths in that distribution.

| Target | What it does |
|---|---|
| `image` | Builds the reviewer image `IMAGE_NAME:IMAGE_TAG` from a fresh base image, then prints `built <name>:<image tag>` |
| `image-scan` | Scans it with Trivy (`TRIVY_IMAGE`); fails on a HIGH or CRITICAL vulnerability that has a fix |
| `image-push` | Tags it as `IMAGE_REGISTRY/IMAGE_NAME:IMAGE_TAG` and pushes it (run `docker login` first), then prints `pushed <registry>/<name>:<image tag>` |
| `image-ci` | For the pipeline: builds with BuildKit without a Docker daemon into `image.tar`, and scans it into `trivy-report.json` |
| `defaults-file` | Tier 2: writes the settings file `DEFAULTS_FILE` with `ai-review config init`; never overwrites. Its folder must exist |
| `config-validate` | Tier 2: checks the settings file `DEFAULTS_FILE` |
| `compose-up` | Tier 2: starts or updates the Compose service in `COMPOSE_DIR` and waits until it is healthy |
| `compose-down` | Tier 2: stops it; the data volume is kept |
| `compose-check` | Tier 2: `ai-review secrets check` in the service's container |
| `compose` | Tier 2: any `docker compose` command, e.g. `make compose ARGS="logs -f"` |
| `helm-deploy` | Tier 2: installs or upgrades the chart |
| `helm-uninstall` | Tier 2: uninstalls the chart; the volume is kept |
| `admin` | Tier 2: the admin command, e.g. `make admin ARGS="configuration get --output defaults.yaml"` |
| `openapi` | Writes `openapi.json` from the code |
| `sync`, `lint`, `format`, `test-unit`, `test-functional`, `test-integration`, `test-all` | Development: dependencies, checks and tests |

The parameters in `.env.local`:

| Parameter | Used by | Value |
|---|---|---|
| `WSL_DISTRO` | Docker targets, on Windows | The WSL distribution with Docker, e.g. `Ubuntu-22.04` |
| `IMAGE_NAME` | `image*`, deploying targets | The name of the reviewer image, e.g. `ai-review` |
| `IMAGE_TAG` | `image*`, deploying targets | The image tag of the reviewer image, e.g. `1.0.0` |
| `IMAGE_REGISTRY` | `image-push`, deploying targets | The registry path, e.g. `registry.example.com/platform`. Empty: the local image only |
| `TRIVY_IMAGE` | `image-scan`, `image-ci` | Trivy's image, e.g. `aquasec/trivy:0.77.0` |
| `DEPLOY_IMAGE` | deploying targets | The exact reviewer image to run, e.g. `registry.example.com/platform/ai-review@sha256:<digest>`. Empty: `IMAGE_REGISTRY/IMAGE_NAME:IMAGE_TAG`, or the local image without a registry |
| `DEFAULTS_FILE` | `defaults-file`, `config-validate` | The path of the Tier 2 settings file, e.g. `/opt/ai-review/defaults.yaml` |
| `MODEL_ADAPTER`, `MODEL_NAME` | `defaults-file` | `config init`'s `--adapter` and `--model` |
| `VERIFIER_MODEL`, `MODEL_REGION`, `MODEL_ENDPOINT_HOST`, `MODEL_CONTEXT_WINDOW` | `defaults-file` | `config init`'s `--verifier-model`, `--region`, `--endpoint-host`, `--context-window`; each only when set |
| `COMPOSE_DIR` | `compose*` | Your copy of `deploy/compose`, with `service.env` and `defaults.yaml` |
| `AI_REVIEW_HOST_PORT` | `compose*` | The port on 127.0.0.1. Empty: `8080` |
| `HELM`, `HELM_RELEASE`, `HELM_NAMESPACE`, `HELM_VALUES` | `helm-*` | The helm command, the release name, the namespace and your values file |
| `ADMIN_ENV_FILE` | `admin` | The file with the [admin command's variables](#administer-the-service) |
| `ADMIN_WORK_DIR` | `admin` | The folder the admin command reads and writes files in |
| `HOST_USER` | `admin`, `defaults-file` | Your `uid:gid` (`id -u`, `id -g`), so the files they write are yours |

The deploying targets (`defaults-file`, `config-validate`, `compose*`, `helm-deploy`, `admin`) run
`DEPLOY_IMAGE` if it is set, else `IMAGE_REGISTRY/IMAGE_NAME:IMAGE_TAG`, else the local `IMAGE_NAME:IMAGE_TAG`.

### The source's own pipeline

When the source code is a GitLab project, its pipeline runs `make lint`, `make test-unit` and `make image-ci`. It
has no `.env.local`; the parameters are CI/CD variables defined in `.gitlab-ci.yml`, and can be changed in the
project's CI/CD settings:

| Variable | Value in `.gitlab-ci.yml` |
|---|---|
| `IMAGE_NAME` | `ai-review` |
| `IMAGE_TAG` | `$CI_COMMIT_SHORT_SHA` |
| `TRIVY_IMAGE` | `aquasec/trivy:0.77.0` |
| `SELF_REVIEW_IMAGE` | Not set. See below |

The `product-image` job needs a runner with the runner tag `image-build` that may run privileged containers
(BuildKit needs it). Every other job runs on unprivileged runners.

**The source's own merge requests can be reviewed.** Its `.gitlab-ci.yml` has the AI review jobs, with the image
taken from the CI/CD variable `SELF_REVIEW_IMAGE`. That variable is not set anywhere by default, so there is no
AI review job until you set it. To switch it on, in the source's GitLab project:

1. Put a reviewer image into your registry (`make image image-push`).
2. In **Settings → CI/CD → Variables**, add `SELF_REVIEW_IMAGE`: that image with its image tag,
   `<reviewer image>:<image tag>`.
3. Add the Tier 1 CI/CD variables of [step 5](#5-set-the-cicd-variables) and register a runner with the runner
   tag `ai-review` ([step 4](#4-register-a-runner)), as for any project. `ai-review-rules.yaml` in the root holds
   the review settings of the source's own merge requests.

To switch it off again, delete `SELF_REVIEW_IMAGE`.

## Licensing

The reviewer is an automated, shared user of an AI model that reads your company's code. Use **company accounts
only**: a company API account (Anthropic, OpenAI, Gemini **paid tier**), a cloud platform (AWS Bedrock, Azure
OpenAI, Google Vertex AI) or your own model server. Personal chat subscriptions (Claude Pro or Max, ChatGPT Plus
or Pro, Google AI Pro or Ultra) forbid this use, and a business seat belongs to one named person. The Gemini
API's free tier may use what it receives to improve Google's products, so it is not usable for code. Before you
start, check your provider's current terms on data retention and training, data residency (choose the region
before creating projects) and spend limits (one key per environment, each with a limit).
