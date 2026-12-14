# Changelog

Versions follow [semantic versioning](https://semver.org/). The reviewer image uses the semantic version as
its image tag (`1.0.0-rc.1`); the Python package writes the same version as Python does (`1.0.0rc1`), and
`ai-review --version` prints it that way.

## Unreleased

### Removed

- **The admin command and the administrator API (Tier 2).** `ai-review admin` (configuration, webhooks sync,
  report), the endpoints `/v1/configuration*`, `/v1/report`, `GET /v1/reviews` and
  `POST /v1/reviews/{id}/attempts`, and `AI_REVIEW_ADMINS` are gone. A failed review is retried with the CI job
  or the comment `/ai-review retry`.
- **Changing the settings while the service runs.** The service reads `defaults.yaml` at start, and only then: no
  revisions on the volume, no restart in place, no roll-back to a previous revision. A change is applied by the
  setup script's `--upgrade`, which checks the file first and restarts the service.
- **`deploy/compose/README.md`, `service.env.example` and `deploy/aws/README.md`**: the setup scripts write the
  files, and their `--help` and the README describe them.
- **The manual job "ai-review: review now".** A rerun or Retry of the `ai-review` job reviews again, so the
  template has one job. Gone with it: `--on-demand` of `ai-review ci`, `run` and `submit`, `--full` of `submit`,
  and the endpoint `POST /v1/reviews`. In Tier 2 the comments `/ai-review` and `/ai-review full` still ask for a
  review that never blocks.
- **Answers without a review.** The gate no longer answers "This commit was already checked" (`reused`), "AI
  review already passed for this MR" (`not_needed`), "This MR is a draft" or "AI review skipped" from the MR's
  state: every run of the job reviews.
- **The settings `triggers.pipeline` (`every_push`, `until_clear`, `off`) and `triggers.review_drafts`.** Every
  pipeline reviews; `until_clear` let a large change pass unreviewed once a small later commit cleared the gate.
  A settings file or `ai-review-rules.yaml` that still sets them is refused, and the message names the setting:
  delete those lines before you upgrade (Tier 2: in `/opt/ai-review/defaults.yaml`, then `--upgrade`).
- **`ai-review config show --label`**: labels no longer change a setting.

### Added

- **Setup scripts for Tier 2:** `deploy/setup/setup-compose.sh`, `setup-k8s.sh` and `setup-aws.sh`, each with
  `--install`, `--upgrade` and `--uninstall`. They keep the settings file in `/opt/ai-review/defaults.yaml`, read
  secrets from the environment or ask for them, start or restart the service, and create the projects' comment
  webhooks (`--webhook-group`; active projects only, since a project scheduled for deletion refuses one, and
  GitLab's reason is shown when one is refused). `ai-review deploy-files --output <folder>` writes them with the
  bundle and the
  chart; `make service-install`, `service-upgrade` and `service-uninstall` run them.

### Fixed

- **The Tier 1 time-limit message names the right setting.** "AI review stopped 2 minutes before the
  CI job's time limit" told people to raise "the component's timeout input"; there is no CI component. It
  now says to raise `timeout` in the AI review job.
- **A review of an already reviewed commit reviews it again.** Before, it had no diff and only rechecked the
  open findings from their title, so the model called 11 Secret Detection findings obsolete ("No longer
  applies") at the very commit they were raised on. It now reviews the last review's range again (kept in the
  MR's state; the whole MR diff for an MR reviewed before this version).
- **A recheck reads the whole finding and the replies.** The model gets the finding as it was posted and what
  people replied in its thread, is no longer told that its code changed, and knows that `[REDACTED: …]` is a
  hidden secret, not removed code.
- **A recheck reads the code the finding was raised on.** Each finding now records that commit (for a secret, the
  commit Secret Detection names), and the recheck shows its code and where that line is at the head. Before, the
  model saw only the head's code at the old line number: a secret that had moved from line 142 to 208 was called
  fixed, and the next review raised it again ("Reappeared"). Findings posted before this version have no commit
  recorded and are rechecked from the head, as before.
- **A rerun reviews again.** A rerun or Retry of the job on the same commit used to reuse the earlier outcome
  without the model, so a reply in a thread was never read and a fixed or disputed finding stayed as it was. It
  now reviews the last review's range again, rechecks every open finding with its code and judges new replies.

### Changed

- **Helm: `seedDefaults` is now `defaults`**, mounted at `/config/defaults.yaml`; Compose mounts it there too, and
  reads the image, port and listen address from `.env` (`AI_REVIEW_LISTEN` is new).
- **The label `ai-review::skip` is a condition of the job.** The template's `rules` leave the `ai-review` job out
  of the pipelines of an MR with the label; before, the job ran and passed at once. Paste the new template.
- **Drafts are reviewed like any MR.** Before, the job failed on a draft without a review.
- **A review may write 100 000 output tokens** (`budget.per_review.max_output_tokens` and
  `AI_REVIEW_MAX_OUTPUT_TOKENS`; before: 30 000).

- **A reply in an open thread is answered.** Reply why a finding needs no fix, without resolving the thread,
  and the next review judges it: "👍 Accepted: …" (and the thread resolved) when the reason holds, "↩️ The
  reason given does not hold. …" when it does not. Resolving the thread afterwards still accepts the finding.
  A reply that gives no reason, such as a question, gets no answer.
- **The image carries the Compose bundle and the Helm chart.** `ai-review deploy-files compose|helm --output
  <folder>` writes them out, so the reviewer image is all an installation needs.
- **Helm: the secrets follow `secrets.provider` of the settings file.** `environment` needs `existingSecret`,
  `kubernetes` needs `secretFiles` mounted at `secrets.kubernetes.directory`; with `vault` the chart mounts a
  short-lived service account token for Vault's audience (`vault.tokenAudience`) at `secrets.vault.token_file`,
  and with `aws` the pod's IAM role is enough. `networkPolicy.egress.secretStore` allows the store.
- **High findings fail the pipeline by default.** `gate.fail_on` now defaults to `high` (before: `critical`),
  so a confirmed high finding, such as a rollback removed from a transaction, blocks the merge. A project that
  wants only critical findings to block sets `gate.fail_on: critical`.
- **Severity leans up, not down.** When two severity levels fit, the model now uses the higher one, and data
  left inconsistent or a service that stops working until a restart is critical. The verifier may raise a
  severity as well as confirm it; the higher of the review's and the verifier's severity counts. Before, the
  scale said "use the lowest level that fits" and the verifier could only lower it.
- **Every push is reviewed by default.** `triggers.pipeline` now defaults to `every_push`: each pipeline reviews
  the commits pushed since the last finished review, also after the gate has passed. Before, the default
  `until_clear` stopped reviewing once the gate passed. A project can still choose `until_clear`. The last
  finished review (passed or blocked) is the starting point; a review that crashes, or is cancelled before it
  posts its results, does not move it.
- **No default model.** Every installation chooses its model provider and model; nothing is chosen for it.
- **Tier 1 is configured with CI/CD variables only.** `AI_REVIEW_MODEL_ADAPTER` and `AI_REVIEW_MODEL` are
  required; the connection (`AI_REVIEW_MODEL_API_KEY`, `AI_REVIEW_MODEL_BASE_URL`, `AI_REVIEW_MODEL_REGION`,
  `AI_REVIEW_MODEL_PROJECT`, `AI_REVIEW_MODEL_CONTEXT_WINDOW`) depends on the adapter, and
  `AI_REVIEW_MAX_INPUT_TOKENS`, `AI_REVIEW_MAX_OUTPUT_TOKENS`, `AI_REVIEW_MAX_CONCURRENCY` and
  `AI_REVIEW_MAX_WORKSPACE_MB` change the limits. A Tier 1 job no longer reads a settings file. Every project
  that has the AI review jobs is reviewed unless it sets `enabled: false`. A review takes at most 30 minutes
  (`budget.per_review.timeout_min`); a shorter job time limit shortens it, a longer one never lengthens it.
- **No CI component and no Git tag.** The reviewer is delivered as a Docker image only. Projects paste the two
  AI review jobs into their `.gitlab-ci.yml`; `ai-review ci-template --image <image>:<tag>` prints them. Each job
  runs one command, `ai-review ci` (Tier 1 or Tier 2, by `AI_REVIEW_SERVICE_URL`). The review reads the
  pipeline's Secret Detection, SAST, dependency scanning and Code Quality reports from GitLab in both tiers.
  `ai-review run` lost `--secret-report`, `--report` and `--reports-json`, and gained `--pipeline`.
- **Tier 2's settings file** (`defaults.yaml`) is required; the Helm chart requires `seedDefaults`.
  `ai-review config init` writes it for a chosen adapter, naming the same variables as Tier 1, and
  `make defaults-file` runs it. Its `--location` option is now `--region`.
- The Compose bundle's secrets file is `service.env` (template `service.env.example`), and its host port can be
  changed with `AI_REVIEW_HOST_PORT` (default 8080).
- Build and deploy through `make` targets, with parameters in `.env.local` (template `.env.example`).
  `make image` ends with `built <name>:<image tag>`, `make image-push` with `pushed <registry>/<name>:<image tag>`.
- The README is rewritten as a hand-written user guide. `ai-review docs readme` is removed; `make openapi` writes
  `openapi.json`.

- **The job log shows what the review is doing.** `ai-review run` writes a line per step (prepare, filter,
  triage, review, verify, publish), with counts and the tokens each model step spent, and a last line with the
  time and all tokens. `LOG_LEVEL` now defaults to `INFO` in the job; `WARNING` shows only the verdict. The
  HTTP client's line per request shows only at `DEBUG`, in both tiers. Each model call has its own line too:
  its step, its tokens (with the part served from the prompt cache) and the tools the model asked for, by name.
- **Resolving a thread is no longer accepting its finding.** The next review judges why: a person's reply that
  holds accepts the finding ("👍 Accepted: …"); one that does not reopens the thread once with the reviewer's
  reason, and resolving it again then accepts the finding; a thread resolved without a reply is reopened with a
  request for the reason. One model call per review (`model.verifier_model`), only when there are replies to
  judge. Deleting a thread still accepts its finding.
- **Secrets that look like placeholders are not raised.** A Secret Detection match whose value contains
  `EXAMPLE`, `FAKE`, `DUMMY`, `TEST` and the like, has a run of sequential or repeated characters, or whose
  line says it is fake, gets no thread and never blocks; the job log counts them. An open finding of such a
  value is resolved ("✅ Not raised any more: …").
- **Re-reviews read only what is new.** After new commits the review gets the changes since the last
  review and, for each open finding, the MR's change around it (or the code at the head), and is told so;
  the model fetches anything else with its tools. Files changed only by a target branch merged into the MR
  are left out.
- **The summary note shows only open issues, and only while there are some.** Its table lists the open
  findings (severity, where, issue; no state column) and, under it, each one explained in two or three
  sentences: the model writes a brief per finding. A fixed or accepted finding leaves the table. *What
  changed* (the MR's description says it; the model no longer writes it), the scope and the placeholder
  secrets are no longer in the note. With nothing open the note is deleted, and the review's state is kept
  in a draft note of the bot user, which only the bot sees; the note returns when an issue opens, or to
  warn that a review was partial or ran without Secret Detection. The job log's publish line then says
  "nothing open, so no summary note".
- **Files a partial review could not read are read next time.** The summary note's state block remembers
  them (`unread`, written only when there are some); the next review reads their whole MR diff, also on the
  same commit. The partial-review message says "The next review reads them."
- **Binary files block.** A binary file the reviewed range adds or changes is a critical finding (category
  `binary`, a thread on the MR), found and rechecked by code; accept a wanted one by replying why and
  resolving its thread.
- **The AI review jobs open the environment `ai-review`** (`action: access`, no deployment), so CI/CD
  variables scoped to it — the GitLab and model tokens — reach only these jobs, not a project's other jobs.
- **Cheaper reviews of large MRs.** Tokens served from the provider's prompt cache count a tenth against
  `budget.per_review` / `AI_REVIEW_MAX_INPUT_TOKENS`. The calls after "submit now" keep the same tools, so
  the cache still serves them (only the last allowed call offers the submit tool alone). The review and
  investigation prompts ask the model to put the tool calls it needs into one reply.

### Fixed

- The Helm chart refused to install without a Kubernetes Secret, so on Kubernetes the service could not read
  Vault or AWS Secrets Manager itself, although the settings file offers both.
- The reviewer image had neither the Compose bundle nor the Helm chart: whoever received only the image could
  not install Tier 2.
- Tier 2: a configuration change waited for every open long poll (`?wait=`) to time out before the service
  restarted, so an operator or client waiting for the change to apply delayed it by up to 30 seconds. A
  draining service now answers long polls at once.
- Tier 1: a CI job time limit longer than the review's own (`budget.per_review.timeout_min`, 30 minutes)
  raised the review's limit to the job's minus 3 minutes; a 60-minute job gave a 57-minute review. The job's
  limit now only shortens a review.
- On Windows, stopping a git command ran `taskkill` in a way that held up everything else the process was
  doing (other reviews, API requests) until it ended. It now runs alongside.
- The Anthropic adapter (and Claude on Vertex AI) did not mark a step's first message for prompt caching, only
  the system prompt and the tools: every turn of the review paid for its first message (up to half the context
  window) in full. A 131-file MR spent the whole 300k-token limit this way and was cut short.
- The AI review jobs took the `default:` section of the project's `.gitlab-ci.yml` (its `before_script`,
  cache and so on), so a project's set-up commands ran in the reviewer image and failed the job. The jobs now
  set `inherit: default: false`.
- The double-check of findings did not know the project's `instructions`, so it could reject a finding
  that breaks a team rule but is not a bug (a missing test, for example) as a matter of taste. It now judges
  such findings by the rule they name.
- Tier 2: a model provider changed through the configuration API was not used by the review processes, which
  kept connecting with the provider of the settings file the service started from.

## 1.0.0-rc.1 — 2026-12-06

The first release candidate: everything planned for 1.0, for the acceptance test.

### What it does

- Reviews every merge request in its pipeline with one AI model and posts the result like a human reviewer:
  a summary note and threads on the changed lines. Reviews what the MR changes, not the code around it.
- The whole MR is reviewed in one conversation: noise is filtered and the diff compressed, triage picks what
  needs attention and the context to read, child agents answer questions from the code, and every finding is
  verified before it is posted.
- A merge gate: a finding at or above `gate.fail_on` (default: high) whose thread is unresolved fails the
  pipeline. Fixing the code or resolving the thread clears it; later pipelines re-review only while the MR is
  blocked (or on every push, if the project asks).
- Threads are updated, never repeated: fixed findings are resolved by the reviewer, findings in deleted code are
  closed, a person's decision stays.
- A system error never fails a pipeline: the job passes with a warning and the MR explains what happened.
- Project settings in `ai-review-rules.yaml` (opt-in or opt-out, kill switch, `external_processing: forbidden`,
  strictness, monorepo components, team rules in plain language), read from the target branch.
- GitLab Secret Detection's report keeps detected secrets away from the model; further analyser reports (SAST,
  dependency scanning, Code Quality) are given to the review as advisory input.
- Seven routes to a model: Anthropic, OpenAI, Gemini (paid tier), AWS Bedrock, Azure OpenAI, Google Vertex AI and
  any OpenAI-compatible server with tool calling (vLLM); keyless cloud identities where the platform offers them.
- Token and time limits per review; a partial review publishes what it confirmed and says what it left out.

### Two installation tiers

- **Tier 1 — CI only:** the review runs in the MR's job (`ai-review run`); nothing to operate.
- **Tier 2 — CI plus a service** (`ai-review serve`): `/ai-review`, `/ai-review full`, `/ai-review retry` and
  `/ai-review ask` comments; resume of a failed review from the step that failed; a daily token budget; settings
  changed without redeploying (`ai-review admin configuration`); comment webhooks managed with
  `ai-review admin webhooks sync`; a usage report (`ai-review admin report`); secrets from the environment, a
  Kubernetes Secret, Vault/OpenBao or AWS Secrets Manager; CI jobs authenticate with GitLab ID tokens and never
  see the model or GitLab keys.
- Installation: a Helm chart (Helm 3 and 4), a Docker Compose bundle and AWS notes. One hardened replica: non-root,
  read-only root filesystem, no capabilities, default seccomp — the service refuses to start without them.

### Tested with

- GitLab CE 19.6.2 and GitLab Runner 19.6.2 (Kubernetes executor) on k3s 1.35.5: the full integration suite —
  both tiers end to end, the CI component, races, failures, security and parity with the emulators — passed in
  two consecutive runs.
- Python 3.15; the image is built on `python:3.15-slim` and scanned for HIGH and CRITICAL vulnerabilities.

### Known limitations of this candidate

- **No real model provider has been used yet.** Every automated test talks to an emulator of the providers'
  APIs, written from their documentation. The live checks against real providers (one review each, measured
  tokens) are still to be run, during the acceptance test.
- The CI component has been run on the Kubernetes executor; a run on the Docker executor is still to be done.
- Not yet checked on a real cluster: the file permissions (`defaultMode`, `fsGroup`) that let the service read a
  mounted Kubernetes Secret (`ai-review secrets check` reports a file it cannot read), and the exact IAM action
  names for keyless Bedrock access.
- On GitLab 19.6.2 the pipeline of an MR from a fork ran in the target project when the fork's author was a
  Developer there; the job still treats it as a fork MR (advisory, on request).
- Not supported: ECS/Fargate (no block storage for SQLite), more than one replica, a database other than SQLite.
