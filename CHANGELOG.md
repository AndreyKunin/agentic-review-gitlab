# Changelog

Versions follow [semantic versioning](https://semver.org/). The reviewer image uses the semantic version as
its image tag (`1.0.0-rc.1`); the Python package writes the same version as Python does (`1.0.0rc1`), and
`ai-review --version` prints it that way.

## Unreleased

### Changed

- **No default model.** Every installation chooses its model provider and model; nothing is chosen for it.
- **Tier 1 is configured with CI/CD variables only.** `AI_REVIEW_MODEL_ADAPTER` and `AI_REVIEW_MODEL` are
  required; the connection (`AI_REVIEW_MODEL_API_KEY`, `AI_REVIEW_MODEL_BASE_URL`, `AI_REVIEW_MODEL_REGION`,
  `AI_REVIEW_MODEL_PROJECT`, `AI_REVIEW_MODEL_CONTEXT_WINDOW`) depends on the adapter, and
  `AI_REVIEW_MAX_INPUT_TOKENS`, `AI_REVIEW_MAX_OUTPUT_TOKENS`, `AI_REVIEW_MAX_CONCURRENCY` and
  `AI_REVIEW_MAX_WORKSPACE_MB` change the limits. A Tier 1 job no longer reads a settings file. Every project
  that has the AI review jobs is reviewed unless it sets `enabled: false`. The review's time limit is the job's.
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

### Fixed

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
- A merge gate: a finding at or above `gate.fail_on` (default: critical) whose thread is unresolved fails the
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
