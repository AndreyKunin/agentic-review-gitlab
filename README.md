# AI Code Review for GitLab

AI Code Review provides an automated first-pass code review for every GitLab merge request (MR). It posts feedback directly in the MR the way a human teammate would: an inline comment thread on each problem it finds, plus one summary note listing all open issues and the overall pipeline verdict. The reviewer runs as a GitLab CI/CD job (`ai-review`) inside merge request pipelines, scopes its analysis strictly to what the MR changes, and fails the pipeline if a blocking issue remains unresolved until someone pushes a fix or explains in the thread why no change is needed.

Each repository controls whether AI Code Review runs, how strictly it gates pipelines, and which custom team rules it enforces through a small YAML file (`ai-review-rules.yaml`) stored on the target branch. The reviewer works with Anthropic, OpenAI, Google Gemini, AWS Bedrock, Azure OpenAI, Google Vertex AI, and self-hosted OpenAI-compatible model servers (such as vLLM). Always connect through a company-managed provider account rather than a personal subscription (see [Licensing](#licensing)).

**Contents**

- [Overview](#overview)
  - [What you see in a merge request](#what-you-see-in-a-merge-request)
  - [Deployment tiers: Tier 1 vs. Tier 2](#deployment-tiers-tier-1-vs-tier-2)
  - [Key terminology](#key-terminology)
- [How it works](#how-it-works)
  - [Review workflow](#review-workflow)
  - [Diff compression](#diff-compression)
  - [The agent loop](#the-agent-loop)
  - [Token and time budgeting](#token-and-time-budgeting)
  - [System architecture and adapters](#system-architecture-and-adapters)
  - [Model adapters](#model-adapters)
  - [Secret stores and state persistence](#secret-stores-and-state-persistence)
  - [End-to-end execution flows](#end-to-end-execution-flows)
  - [Configuration model](#configuration-model)
- [Installation](#installation)
  - [Prerequisites](#prerequisites)
  - [Build the reviewer image](#build-the-reviewer-image)
  - [Install Tier 1](#install-tier-1)
  - [Install Tier 2](#install-tier-2)
  - [Migrate from Tier 1 to Tier 2](#migrate-from-tier-1-to-tier-2)
  - [Upgrade, reconfigure, and uninstall](#upgrade-reconfigure-and-uninstall)
- [Configuration](#configuration)
  - [Tier 1: CI/CD variables](#tier-1-cicd-variables)
  - [Tier 2: Review Service configuration](#tier-2-review-service-configuration)
  - [Project settings: `ai-review-rules.yaml`](#project-settings-ai-review-rulesyaml)
- [Using AI Code Review in merge requests](#using-ai-code-review-in-merge-requests)
- [Troubleshooting](#troubleshooting)
- [Security](#security)
- [Command reference](#command-reference)
- [API reference (Tier 2)](#api-reference-tier-2)
- [Building and deploying from the source with make](#building-and-deploying-from-the-source-with-make)
- [Licensing](#licensing)
- Changes in each version: [CHANGELOG.md](CHANGELOG.md)

## Overview

AI Code Review is a standalone program that runs autonomously inside GitLab merge request pipelines under a dedicated GitLab bot user. It is neither an IDE plugin nor a separate chat window—all feedback, replies, and gate verdicts live natively inside GitLab.

What AI Code Review does:

- **Reviews only the change, not the whole repository.** It inspects what the MR adds, modifies, and removes, pulling in only the surrounding code required to judge that change. Pre-existing issues in untouched code are out of scope.
- **Focuses on issues that static linters miss**: It looks for logic errors, security holes, broken contracts between parts of the codebase, missing error handling, and violations of your team's written rules. It intentionally ignores formatting, naming style, and import ordering so your linters handle those.
- **Double-checks every finding before posting.** Each candidate finding goes through an independent verification pass—a separate model call specifically instructed to disprove it—before anything appears in GitLab.
- **Tracks findings across commits.** Each issue keeps one comment thread for the entire lifetime of the MR. When you push a fix, the reviewer confirms the fix in that thread and resolves it rather than posting duplicates.
- **Evaluates developer replies.** If you believe a finding is wrong or accept the risk, reply in its thread with your rationale. On the next review run, the reviewer weighs your explanation against the code and your team rules, then either accepts and resolves it or explains why the rationale does not hold.
- **Gates pipelines only on serious problems.** Open findings at or above your configured blocking severity fail the `ai-review` job. Minor problems are posted as feedback without blocking merges.

What AI Code Review does **not** do: it never modifies your code, pushes commits, approves MRs, merges branches, or edits or resolves comments written by humans. Operational problems of the reviewer itself—such as a model provider outage—exit with a warning (`exit 2`) and never fail your pipeline.

### What you see in a merge request

Each review produces two kinds of comments in GitLab: an **inline comment thread** anchored to the changed line for each qualifying finding, and **one summary note** covering the entire MR.

**Example inline finding thread posted by the bot user:**

![Thread](./static/review-thread.jpg)

Each finding thread includes:

- **Header**: Severity icon (🔴 critical, 🟠 high, 🟡 medium, ⚪ low), issue category, and a persistent finding ID that remains unchanged for the lifetime of the MR.
- **Title, explanation, and evidence**: A concise description of the bug and the exact code snippet quoted from the diff.
- **Suggested fix (when available)**: Rendered as a GitLab `suggestion` block so you can apply the patch directly with GitLab's Apply suggestion button.
- **Rule reference (when applicable)**: Displays the rule ID when the finding violates a team rule defined under instructions in `ai-review-rules.yaml`.

**Example summary note posted on the MR:**

![Summary](./static/review-summary.jpg)

The summary note tracks only open issues. Once a finding is fixed or accepted, it leaves the table, and when nothing remains open, the reviewer deletes the summary note entirely (unless it must remain visible to warn about a partial review or a missing Secret Detection scan). The summary note never describes what the MR implements—that belongs in the MR description.On subsequent review runs, the reviewer updates existing threads with status replies:

|Bot reply  |Meaning  |Thread state |
|---        |---      |---          |
|✅ Fixed in 4e5f6a7.	|The issue is resolved at that commit	|Resolved |
|No longer applies: the code was changed or removed in 4e5f6a7.	|The code referenced by the finding no longer exists	|Resolved|
|⚠️ Reappeared in 4e5f6a7.	|A previously fixed issue was reintroduced	|Reopened|
|👍 Accepted: …	|Your explanation for not fixing the issue holds	|Resolved|
|↩️ The reason given does not hold. …	|Your explanation was weighed and rejected, with an explanation of why	|Stays open|
|↩️ Reopened: the reason given does not hold. …	|Same as above, for a thread you resolved	|Reopened|
|↩️ Reopened: please reply why this finding needs no fix, then resolve the thread. …	|You resolved the thread without posting a reason	|Reopened|
|✅ Not raised any more: …	|A Secret Detection finding whose value now looks like a placeholder|Resolved|

For a step-by-step walkthrough from opening an MR to merging, see [Using AI Code Review in merge requests](#using-ai-code-review-in-merge-requests).

### Deployment tiers: Tier 1 vs. Tier 2

You can deploy AI Code Review in two ways. Both execute the exact same review engine, post identical threads and summary notes, and enforce the same pipeline gate; they differ in **where reviews run** and **where secrets live**.

**Tier 1 (CI-only)** runs directly inside GitLab CI jobs on dedicated GitLab runners, requiring no additional infrastructure. The `ai-review` job executes the review itself using the bot access token and model credentials injected from masked, environment-scoped CI/CD variables.

```mermaid
flowchart LR
  dev["Developer"] -->|"pushes commits to MR"| gl["GitLab"]
  gl -->|"triggers MR pipeline<br/>(skipped if ai-review::skip)"| sd["secret_detection<br/>& analyzer jobs"]
  sd -->|"uploads pipeline reports"| gl
  gl -->|"starts ai-review job +<br/>masked CI/CD variables<br/>(env: ai-review)"| runner["Dedicated GitLab Runner<br/>runner tag: ai-review (sandboxed)"]
  runner -->|"runs reviewer image<br/>(ai-review ci)"| job["AI Review Job<br/>(ephemeral workspace)"]
  job -->|"reads MR, target-branch ai-review-rules.yaml,<br/>pipeline reports & private Git clone"| gl
  job <-->|"redacted diff & tool results /<br/>tool calls & findings"| model["Model Provider<br/>(1 configured adapter)"]
  job -->|"posts threads, replies, summary note & hidden state,<br/>exits 0 (pass), 1 (block), or 2 (warning)"| gl
```

**Tier 2 (Review Service)** centralizes review execution in one hardened container backed by one persistent block volume, hosted behind HTTPS on either a single Linux machine (Docker Compose) or Kubernetes/Amazon EKS (Helm). In Tier 2, CI jobs hold no static secrets; instead, each job authenticates to the Review Service with a short-lived GitLab ID token and waits for the verdict. The service keeps all bot tokens and model keys inside a dedicated secret store, enforces an organization-wide daily token budget, checkpoints completed steps so interrupted reviews resume where they stopped, and responds to interactive `/ai-review` comment commands delivered by GitLab webhooks.

```mermaid
flowchart LR
  dev["Developer"] -->|"pushes to MR or comments<br/>/ai-review ..."| gl["GitLab"]
  gl -->|"MR pipeline<br/>(secret_detection then ai-review)"| runner["Dedicated GitLab Runner<br/>runner tag: ai-review"]
  runner -->|"runs ai-review ci<br/>(no secrets in CI)"| job["AI Review CI Job"]
  job -->|"HTTPS POST gate-checks &<br/>GET outcome<br/>(GitLab ID token)"| proxy["HTTPS Reverse Proxy / Ingress<br/>(TLS termination)"]
  gl -->|"HTTPS webhook<br/>POST /v1/gitlab-events<br/>(GITLAB_WEBHOOK_SECRET)"| proxy
  proxy --> svc["Review Service<br/>(1 container, /work scratch)"]
  svc <--> db[("Persistent Block Storage (/data)<br/>SQLite DB & daily backups")]
  secrets["Secret Store<br/>(service.env, K8s Secret,<br/>Vault/OpenBao, AWS Secrets Manager)"] -->|"loaded at startup"| svc
  svc -->|"reads MR, target-branch ai-review-rules.yaml,<br/>pipeline reports & private Git clone,<br/>posts threads, replies, answers & summary"| gl
  svc <-->|"redacted diff & tool results /<br/>tool calls, findings & answers<br/>(network.allowed_hosts)"| model["Model Provider<br/>(1 configured adapter)"]
  setup["Setup Script<br/>(--install, --upgrade, --uninstall)"] -->|"writes defaults.yaml,<br/>stores secrets & restarts"| svc
  setup -->|"provisions project webhooks<br/>(--webhook-group)"| gl
```

|Capability	|Tier 1 (CI-only)	|Tier 2 (Review Service)|
|--- |--- |--- |
|Infrastructure required	|GitLab runners only	|GitLab runners plus one container with one block volume behind HTTPS|
|Secret storage	|Masked CI/CD variables on the GitLab group	|Inside the Review Service only; CI jobs prove identity with short-lived GitLab ID tokens|
|Installation-level settings (model, limits)	|CI/CD variables	|`/opt/ai-review/defaults.yaml`, applied via the setup script's --upgrade action|
|Project-level settings (strictness, team rules)	|`ai-review-rules.yaml` in the project	|`ai-review-rules.yaml` in the project|
|Pipeline reviews, gating, threads, and summary note	|✅	|✅|
|All 7 model providers	|✅|	✅|
|Per-review token and time limits	|✅|	✅|
|Daily token budget across all reviews	|— (use the provider's spend limit)	|✅|
|Comment commands (`/ai-review` …) and answers to questions	|—	|✅|
|Resume a failed review where it stopped	|— (restarts from the beginning)	|✅|
|Merge requests from forks	|Not reviewed	|Reviewed on request by default (or automatically), never blocking|
|Best suited for	|Trying it out, small teams	|Organization-wide use|

Migrating from Tier 1 to Tier 2 requires no changes to individual projects' `.gitlab-ci.yml` or `ai-review-rules.yaml` files (see Migrate from Tier 1 to Tier 2).

### Key terminology

| Term | Meaning |
|---|---|
| **Bot user** | A GitLab user created solely for the reviewer; all review comments are authored by this user. |
| **Finding** | One problem the reviewer found, with a **severity**: `critical`, `high`, `medium` or `low`. |
| **Thread** | The comment thread the reviewer opens on the changed line of a finding. |
| **Summary note** | One comment per MR listing open findings and the review's outcome. Updated on every review and deleted when nothing remains open. |
| **Gate** | The reviewer's verdict on the pipeline. **Blocked** means an important finding is still open, failing the review job (`exit 1`). **Clear** means nothing stands in the way. |
| **Blocking finding** | A finding at or above the severity the project chose (default `high`) that is neither fixed nor accepted ([Disputing a finding or accepting a risk](#c-disputing-a-finding-or-accepting-a-risk)). |
| **Review range** | The commits analyzed by a review. The first review covers everything from where the MR branch left the target branch; later reviews cover commits pushed since the last review. |
| **Full review, re-review** | A full review reads the whole MR. A re-review reads only the commits pushed since the last review, and rechecks the findings still open. |
| **Partial review** | A review that hit its token or time limit, or encountered an MR too large to read whole. It posts confirmed findings and names the files it did not read closely. |
| **Token** | The text unit AI models count (roughly four characters). Providers bill by tokens, and review limits are enforced in tokens. |
| **Adapter** | The component connecting the reviewer to one kind of external system (a model provider or a secret store). An installation uses exactly one model adapter. |
| **The reviewer image** | The Docker image built from this project's source code ([Build the reviewer image](#build-the-reviewer-image)). Nothing from the reviewer is committed to your GitLab projects; every CI job and the Tier 2 service run this image. |
| **Your project** | A GitLab repository whose merge requests are reviewed and whose `.gitlab-ci.yml` includes the AI review job. |
| **AI review job** | The CI job `ai-review` added to your project's `.gitlab-ci.yml`, printed by `ai-review ci-template`. |
| **Review Service** | Tier 2 only: the centralized HTTP service that executes reviews for CI jobs ([Deployment tiers: Tier 1 vs. Tier 2](#deployment-tiers-tier-1-vs-tier-2)). |

Because **Tag** has two distinct meanings in GitLab and Docker, this document always uses the full term:

| Term | Meaning |
|---|---|
| **Image tag** | The Docker version identifier after : in the image name, for example `1.0.0` in `registry.example.com/platform/ai-review:1.0.0`, indicating which version of the reviewer runs |
| **Runner tag** | A GitLab runner label used for job routing. The `ai-review` job runs only on runners carrying the runner tag `ai-review`.|

In commands and examples, text inside angle brackets (such as `<reviewer image>` or `<image tag>`) is a placeholder you replace with your own value; everything else is written verbatim. Concrete sample values follow with "for example" where helpful.

## How it works

A review is not a single prompt sent to an LLM with a raw diff. Instead, AI Code Review executes a deterministic multi-step workflow: regular code handles everything mechanical—diff compression, secret redaction, context extraction, schema checking, and GitLab publishing—while the AI model is called only where engineering judgment is required.

### Review workflow

```mermaid
flowchart TB
  s0["0. Prepare (code)<br/>review range, drop merge-only & ignored files,<br/>read Secret Detection report, flag real secrets & binaries"]
  s0check{"Secret Detection<br/>report unreadable?"}
  s0abort["Abort before calling model<br/>Post warning, exit 2 (warning)"]
  s1["1. Filter & compress (code)<br/>remove noise, drop non-significant whitespace,<br/>fold repeats, build change map & compressed hunks"]
  s2["2. Triage (1 model call + code guardrail)<br/>rank risk, request context, mark trivial files,<br/>code rejects trivial tag if file can change behavior"]
  s3["3. Gather context (code)<br/>fetch functions (up to 200 lines), definitions (up to 3),<br/>callers (up to 10), requested lines (up to 300), open findings"]
  s4["4. Review (model agent loop + helper agents)<br/>whole MR riskiest-first, read-only tools,<br/>stops at 80% budget or max_review_diff_tokens (partial)"]
  s5["5. Verify (code, then verifier_model)<br/>code drops duplicates & off-diff lines,<br/>model tries to disprove new findings & rechecks open ones"]
  s6check{"New human replies or<br/>thread resolutions?"}
  s6["6. Judge replies (1 small model call)<br/>weigh reasons against code & team rules,<br/>auto-accept on 2nd resolution, reopen if no reason"]
  s7["7. Publish (code)<br/>single batch: new threads, replies, resolves/reopens,<br/>summary note (or delete + draft state if none open)"]
  outcome{"Verdict & gate mode"}
  fail["Exit 1: Pipeline fails<br/>(gate.mode: blocking & open finding at/above gate.fail_on)"]
  warn["Exit 2: Passes with warning<br/>(partial review with no blocker, or reviewer/external error,<br/>gate stays unchanged)"]
  pass["Exit 0: Pipeline passes<br/>(no blocking findings, or advisory/fork/comment review)"]

  s0 --> s0check
  s0check -->|"yes (expired/invalid)"| s0abort
  s0check -->|"no (ok or did not run)"| s1
  s1 --> s2
  s2 --> s3
  s3 --> s4
  s4 --> s5
  s5 --> s6check
  s6check -->|"yes"| s6
  s6check -->|"no"| s7
  s6 --> s7
  s7 --> outcome
  outcome -->|"blocking finding open<br/>& gate.mode: blocking"| fail
  outcome -->|"partial review (no blocker)<br/>or reviewer/external error"| warn
  outcome -->|"clear, or gate.mode: advisory /<br/>fork / comment command"| pass
```

0. **Prepare (code only):** Determines the review range—from where the MR branch diverged from the target branch up to the latest commit on the first review, or from the last reviewed commit to the latest commit on subsequent reviews. Files modified solely because the target branch was merged into the MR are left out because they belong to someone else's already-reviewed change. It removes files matching the project's `ignore` list, loads open findings from earlier runs, and reads GitLab Secret Detection's report from the same pipeline. Every detected real secret is replaced across all model inputs with [REDACTED: `<rule>`] and raised as its own critical finding; obvious placeholders (such as `EXAMPLE_KEY_123456`) are not raised. Any added or changed binary file also becomes a critical finding because neither a human nor a model can review a binary diff. If Secret Detection ran but its report is unreadable, the review aborts before calling the model so code is never sent unscanned.

1. **Filter and compress (code only):** Shrinks noise and compacts diffs so the model can see the entire change at once ([Diff compression](#diff-compression)).

2. **Triage (one model call, no tools):** The model reads a one-line-per-file change map (never raw code), along with the MR title and description, a repository map, and existing pipeline analyzer findings. It identifies which changes need close reading and how risky they are, which files are trivial, what surrounding context risky changes need, and which parts of the repository may be affected. Deterministic code then checks that answer: a file may be classified as trivial only if it cannot alter behavior (documentation, a comment, a pure rename, or a test); every other file is read closely regardless of what triage reported.

3. **Gather context (code only):** Fetches exactly what triage requested so the review model receives a changed function plus its callers rather than a 2,000-line file: the function or class enclosing each risky change (whole up to 200 lines), definitions of named symbols (up to 3 places) and their callers (up to 10), or explicit line ranges (up to 300 lines). During a re-review, it also attaches each open finding along with its surrounding code.

4. **Review (model agent loop):** A single conversation evaluates the entire MR, starting with the riskiest changes, using read-only repository tools to pull additional code on demand (The agent loop). Broad questions requiring heavy reading (for example, `"do all callers of save_batch now pass a list?"`) go to a short-lived helper agent that replies in a few sentences. The step returns candidate findings with file path, line number, quoted evidence, explanation, and an optional suggested fix.

5. **Verify (code, then `verifier_model`):** Code first removes duplicates, findings already raised or accepted in this MR, and findings anchored to lines the MR did not modify. Next, `verifier_model` (which may be a separate model on the same provider or the same model) inspects each remaining finding with its surrounding code and attempts to prove it wrong. A finding is confirmed only if supported by the code; doubtful findings are discarded as noise. The same verification pass rechecks every open finding from prior reviews (still present, fixed, or no longer applies because the code was removed), reading the code both at the commit where the finding was raised and at its current location so shifted lines keep their findings.

6. **Judge replies (one small model call, conditional):** Runs only when a human has replied to or resolved a bot thread since the reviewer's last comment there. It determines whether the person's reason holds given the finding, current code, and team rules ([5. Responding to findings](#5-responding-to-findings)).

7. **Publish (code only):** Opens a thread for each qualifying new finding, replies in updated threads (such as `✅ Fixed in …` or `👍 Accepted: …`), resolves or reopens threads, and rewrites (or deletes) the summary note. Everything is posted in one batch so MR participants get a single notification matching a human review, and the open findings set the verdict and CI exit code.

Every step's output is saved alongside a fingerprint of its inputs. In Tier 2, a resumed review—or a step re-run with identical inputs—reuses saved outputs rather than paying for the same model calls twice

### Diff compression

Raw diffs waste model attention and spend unnecessary tokens. Before calling the model, deterministic code compacts the change without sacrificing visibility—the model can fetch any summarized or omitted lines on demand through its read-only tools.

- **Noise removal:** Lock files, build output and vendored directories (`dist`, `build`, `node_modules`, `vendor`, and similar paths), generated files (identified by filename, `linguist-generated` in the root `.gitattributes`, or a `"generated, do not edit"` marker in the opening lines), minified files, source maps, binary files, and test snapshots are excluded on top of the project's `ignore` list. Every excluded file is named in the summary note with its reason so nothing disappears silently.
- **Compact moves and deletions:** Files renamed or copied without modifications take one line in the change map; deleted files are named without printing their contents; hunks that only delete lines report only how many lines were removed and where.
- **Whitespace suppression: Whitespace-only hunks are omitted except in languages where whitespace is syntactically meaningful (Python, YAML, and Makefiles).
- **Repeated edit folding:** Identical small edits repeated in three or more locations are displayed once alongside the list of locations.
- **Large file summarization:** Any file whose compressed diff exceeds `review.max_file_diff_lines` (default `1500` lines) appears initially only as its change-map line; the model reads specific sections via tools as needed.
- **Structural orientation:** Every diff line carries an explicit line number, and hunks expand upward to start at their enclosing function or class header whenever that header starts at most 15 lines above.

Compression outputs two views: the **change map** (one summary line per changed file, read by triage) and the compressed hunks (read by the review loop).

If the compressed change still exceeds `review.max_review_diff_tokens` (default auto, meaning half the model's context window), AI Code Review never cuts the MR into separate slices, because serious bugs frequently span files. Instead, it reads as many of the riskiest files whole as fit, retains the remaining files in the change map, marks the review partial, and names the unread files so the next review reads them.

### The agent loop

During Step 4, the model reviews iteratively like an engineer navigating a code browser: inspecting changes, querying callers or definitions, and submitting structured findings once it has enough evidence.

```mermaid
sequenceDiagram
  autonumber
  participant E as Review Engine
  participant M as Review Model
  participant T as Read-Only Tools
  participant H as Helper Agent (investigate)

  E->>M: Rules, high-risk compressed diffs, gathered context, change map
  loop Up to review.max_turns (12) rounds within 80% token/time share
    M-->>E: Requests up to 8 tool calls
    alt Standard read-only tools (read_file, grep, find_usages, analyser_reports, etc.)
      E->>T: Executes on private Git clone or pipeline reports (scope-checked)
      T-->>E: Output capped at 16,000 chars, secrets replaced with [REDACTED: rule]
    else investigate (focused sub-question)
      E->>H: Fresh conversation (max 15% tokens each, 40% total, 3 parallel, 8 per review)
      loop Up to review.investigations.max_turns (8) rounds (no nested helpers)
        H->>T: Calls read-only tools
        T-->>H: Bounded, redacted results
      end
      H-->>E: Short answer + up to 5 code quotes
      E->>E: Verifies every quote against files (drops fabricated quotes, marks unverified)
    end
    E->>E: Replaces tool results older than 2 replies with short notes
    E->>M: Returns tool results or verified helper answers
  end
  opt Turn limit, 80% budget share, or time limit nearly reached
    E->>M: Wrap-up prompt: submit findings now (up to 3 wrap-up calls)
  end
  M-->>E: submit_review (structured findings list)
  E->>E: Validates required schema (file, line, severity, evidence, explanation)
  opt Invalid format or output truncated at max_output_tokens
    E->>M: Returns validation errors or "be brief" (up to 2 retries each)
    M-->>E: Corrected submit_review
  end
```
All tools exposed to the model are strictly read-only, restricted to the MR's repository and permitted review scope, capped at 16,000 characters per result, and scrubbed of detected secrets:

|Tool	|What it returns|
|--- |--- |
|`git_diff`	|The compressed diff of a file within the review range|
|`git_log`	|Commits in the review range (author, date, message)|
|`read_file`	|Lines of a file at the MR's latest commit or at the start of the review range|
|`grep`	|Lines matching a search pattern across files in scope|
|`outline`	|Classes and functions defined in a file|
|`find_definition`	|Where a function, class, or variable is defined|
|`find_usages`	|Where a symbol is referenced|
|`analyser_reports`	|Findings from the pipeline's SAST, Dependency Scanning, and Code Quality jobs|
|`request_scope_expansion`	|Permission (with justification) to read a part of the repository not initially expected to be affected; granted up to `review.scope.max_expansions` times|
|`investigate`	|Delegates a targeted question to a short-lived helper agent (below)|
|`submit_review`	|Ends the review loop by returning the structured candidate findings|

Strict bounds ensure every review terminates predictably:

- **Round and batch limits:** At most `review.max_turns` rounds (default `12`) and at most 8 tool calls per model reply.
- **Context compaction:** Once the conversation moves two replies past a tool output, that earlier output is replaced by a short summary note so context does not grow indefinitely.
- **Forced submission:** When turns expire, when the next call would exceed the step's token allocation, or when time is nearly up, the engine tells the model to submit its findings within at most `3` wrap-up calls.
- **Schema checking:** Submitted findings must follow the fixed schema (file, line, severity, evidence, explanation); non-conforming responses are sent back with validation errors up to `2` times.
- **Truncation handling:** Replies cut off at the model's output limit receive `"be brief"` up to `2` times.

**Helper agents** (`investigate`): A focused question such as `"is this value ever null when it reaches save?"` can take 20,000 to 40,000 tokens of code reading just to arrive at a yes-or-no answer. Passing it to `investigate` launches a fresh agent loop with the same read-only tools (unable to spawn nested helpers) and returns only a concise answer plus up to `5` code quotes. Code verifies every quote against the actual file; any quote not found verbatim is stripped and the answer is marked unverified. Each review permits at most review.investigations.max_per_review (default 8) helpers total, `review.investigations.parallel` (default `3`) concurrently, and `review.investigations.max_turns` (default `8`) rounds per helper. All helper questions and answers are listed in the MR summary note.

### Token and time budgeting

Every model request consumes input tokens (prompt text sent) and output tokens (text generated). A typical MR consumes a few tens of thousands of tokens—for example, the [sample job log](#what-the-job-log-shows) consumed roughly 65,000 input tokens (64.6k total, with 33.7k served from the provider's prompt cache) and roughly 3,000 output tokens (3.1k total). Hard per-review and daily limits prevent an unusually large MR from running up unexpected bills.

Per-review limits (`budget.per_review` in Tier 2; `AI_REVIEW_MAX_*` variables in Tier 1):

|Limit	|Default	|Behavior when reached|
|---	|---	 |--- |
|Input tokens|	300,000|Stops reading, verifies findings collected so far, and posts them marked partial|
|Output tokens|	100,000 |Same as above|
|Time	|30 minutes |Same as above. In Tier 1, a CI job timeout under 33 minutes shortens this cap so the review finishes 3 minutes before the job times out|

![Budget](./static/budget.png)

Budget enforcement keeps both accuracy and cost predictable across every phase of a run. During triage and review reading, the engine may spend at most 80% of each per-review limit, reserving the final 20% exclusively for verification so that even a partial review still double-checks its findings before posting. Within the reading share, any individual helper agent is capped at 15% of the review's token budget, all helpers combined are capped at 40%, and the opening prompt (changes plus gathered context) is capped at `review.max_review_diff_tokens` (by default half of the model's context window). Before every LLM call, the loop checks whether the next request would breach its allocation and prompts the model to submit immediately if so.

Because every round of the agent loop resends the same static conversation prefix, providers serve that prefix from their prompt cache at roughly one-tenth the standard cost. Per-review token limits likewise weight cached tokens at one-tenth, whereas reported usage (job logs and the Tier 2 daily budget) counts every token at face value. In Tier 2, completed step outputs are saved so resumed reviews never pay twice for finished steps.

For organization-wide spend control, Tier 2 enforces a daily budget (`budget.daily`) covering all reviews and `/ai-review ask` answers. Before a review starts reading, the service reserves its estimated token requirement plus 30% headroom against the day's remaining budget; if insufficient allowance remains, the review does not start, the MR receives `"⏸ AI review not started: today's token budget is used up. It resets at …"`, and the job exits with a warning. Answers to /ai-review ask use their own smaller allowance (`budget.per_question`). As a final safety net, also configure a spend limit directly with your model provider ([Licensing](#licensing)).

### System architecture and adapters

AI Code Review is structured as one layered program. At its core sits the review engine, which implements the review workflow without depending on where it runs. Surrounding adapters integrate with GitLab, the model provider, the ephemeral Git workspace, read-only model tools, configuration sources, and secret stores. Only the entry points and Tier 2 runtime wrapper differ between tiers.

```mermaid
flowchart TB
  subgraph entry["Entry points"]
    ci["AI Review Job<br/>(ai-review ci)"]
    subgraph t2api["Tier 2 HTTP API (ai-review serve, behind HTTPS TLS)"]
      api["Gate-check endpoints<br/>POST/GET /v1/... (OIDC Bearer)"]
      hook["Webhook endpoint<br/>POST /v1/gitlab-events (webhook secret)"]
    end
  end

  subgraph t2["Tier 2 service runtime"]
    core["Service Core<br/>verifies OIDC & webhook, checks daily budget,<br/>routes reviews & /ai-review ask questions"]
    sup["Supervisor (sole DB writer)<br/>per-MR queue, concurrency limits,<br/>isolated OS processes, step checkpoints"]
    db[("SQLite Database (/data)<br/>queue, checkpoints, token usage, history")]
  end

  gate["Gate Policy<br/>skip, full review, re-review, or advisory"]
  engine["Review Engine<br/>0. Prepare, 1. Filter & compress, 2. Triage, 3. Context,<br/>4. Review loop, 5. Verify, 6. Judge replies"]
  qa["Question Handler (Tier 2)<br/>/ai-review ask (read-only tools + LLM)"]
  pub["Publisher<br/>sole writer of review comments:<br/>threads, replies, resolves, summary & verdict"]

  subgraph adapters["Adapters & configuration"]
    cfg["Configuration<br/>installation vars or defaults.yaml,<br/>target-branch ai-review-rules.yaml, MR options"]
    sec["Secret Stores (4 in Tier 2, CI vars in Tier 1)<br/>environment, kubernetes, vault, aws"]
    gl["GitLab Client<br/>MR metadata, target-branch rules,<br/>pipeline reports, batch publishing"]
    ws["Workspace (/work)<br/>private ephemeral Git clone"]
    tools["Read-Only Tools<br/>repo-scoped & pipeline reports,<br/>max 16,000 chars, secrets redacted"]
    llm["Model Adapters (7)<br/>anthropic, openai, gemini, bedrock,<br/>azure_openai, vertex, openai_compatible"]
  end

  ci -->|"Tier 1 (in-process)"| gate
  ci -->|"Tier 2 (HTTPS + ID token)"| api
  api --> core
  hook --> core
  core --> gate
  core -->|"queues review"| sup
  core -->|"queues question"| qa
  sup <--> db
  sup -->|"spawns isolated process"| engine
  engine -->|"Tier 2: checkpoints, usage & findings"| sup
  sup -->|"Tier 2: invokes Publisher"| pub
  gate -->|"Tier 1: runs review"| engine
  engine -->|"Tier 1: invokes Publisher"| pub

  cfg -.->|"governs policy, engine, budgets & publishing"| gate
  cfg -.-> engine
  cfg -.-> pub
  sec -.->|"startup credentials (Tier 2) / env (Tier 1)"| gl
  sec -.-> llm
  sec -.-> core

  core -->|"OIDC/comment verification & MR read"| gl
  gate -->|"reads MR, threads, state & target rules"| gl
  engine -->|"clones MR & reads pipeline reports"| gl
  engine --> ws
  engine --> tools
  engine <--> llm
  qa --> tools
  qa <--> llm
  qa -->|"posts defused answer"| gl
  tools --> ws
  pub -->|"single batch write"| gl
```

|Part	|Responsibility	|Tier|
|---	|---	|--- |
|AI review job (ai-review ci)|Pipeline job in your project. Tier 1 runs the review itself; Tier 2 asks the Review Service and waits. Exit code sets the gate: 0 pass, 1 blocked, 2 reviewer/external error (allowed to fail, so the pipeline passes with a warning).|Both|
|Gate policy|Decides whether a pipeline skips review (project not enabled, older commit, fork MR), runs a full review, or runs a re-review.|Both|
|Review engine|Executes the multi-step review pipeline (Review workflow).|Both|
|Publisher|The only part that writes review output to GitLab: opens threads, posts replies, resolves or reopens threads, writes or deletes the summary note, and computes the gate verdict from open findings.|Both|
|GitLab client|Reads MR metadata, bot threads, target-branch config, and pipeline reports; posts review changes in a single batch like a human reviewer.|Both|
|Workspace|A private, throw-away Git clone of the MR created per review and deleted afterward. Exposed to the model only through read-only tools.|Both|
|Read-only tools|Bounded repository and analyzer tools callable by the model (The agent loop).|Both|
|Configuration|Loads and validates installation settings, target-branch ai-review-rules.yaml, and MR-level options (Configuration model).|Both|
|HTTP API|Receives gate checks from CI jobs and comment webhooks from GitLab (API reference (Tier 2)).|Tier 2|
|Supervisor|Runs up to concurrency.max_reviews reviews concurrently, each in its own OS process with independent memory and disk limits; persists completed step checkpoints as the sole database writer and publishes completed reviews via Publisher.|Tier 2|
|Database|SQLite database on the service's persistent volume storing queues, saved steps, token totals, and review history. Authoritative MR findings and gate state live in GitLab, so losing the database loses no MR review state.|Tier 2|

### Model adapters

Each installation uses one model adapter, configured with one primary model for reviewing and, optionally, separate `verifier_model` and `triage_model` choices on the same provider. Every adapter exposes an identical interface to the review engine so reviews behave consistently across providers.

|Adapter	|Target service	|Authentication|
|---	|---	|--- |
|`anthropic`	|Anthropic Claude API	|API key|
|`openai`	|OpenAI API	|API key|
|`gemini`	|Google Gemini |API (paid tier)	API key|
|`bedrock`	|AWS Bedrock	|Host or pod IAM role, or AWS access keys|
|`azure_openai`	|Azure OpenAI	|API key or Microsoft Entra ID|
|`vertex`	|Google Vertex AI	|Google Cloud identity|
|`openai_compatible`	|Self-hosted OpenAI-compatible server (e.g., vLLM; must support tool calling)	|Optional API key|

Every adapter automatically retries transient errors (brief provider outages or rate limiting) and converts permanent errors into clear messages displayed in the MR ([Troubleshooting](#troubleshooting)).

### Secret stores and state persistence

In Tier 1, secrets come directly from masked GitLab CI/CD variables. In Tier 2, the Review Service loads its tokens and keys once at startup from a single configured secret store: environment variables (the setup scripts' default), mounted Kubernetes Secret files, HashiCorp Vault or OpenBao, or AWS Secrets Manager ([Secrets](#secrets)).

Between pipeline runs, AI Code Review must remember the last reviewed commit, the gate verdict, and every finding with its state. Rather than requiring external state storage, it stores that metadata directly inside the MR—as a hidden block inside the summary note, or, while no issues are open and the summary note is deleted, inside a private draft note belonging to the bot user (which GitLab never displays to anyone else). Because GitLab is the source of truth in both tiers, Tier 1 requires no database, and a Tier 2 service that loses its SQLite database continues reviewing existing MRs seamlessly.

### End-to-end execution flows
#### Tier 1: The CI job executes the entire review in-process

```mermaid
sequenceDiagram
  autonumber
  actor Dev as Developer
  participant GL as GitLab
  participant SD as secret_detection & Analyzers
  participant Job as ai-review Job (tag: ai-review)
  participant LLM as Model Provider

  Dev->>GL: Pushes commits to MR branch
  alt MR has label ai-review::skip
    GL-->>Dev: MR pipeline runs without ai-review job
  else Normal MR pipeline
    GL->>SD: Runs secret_detection (AST_ENABLE_MR_PIPELINES true) & analyzer jobs
    SD-->>GL: Uploads Secret Detection, SAST, Dependency Scanning & Code Quality reports
    GL->>Job: Starts ai-review job (env: ai-review injects masked CI/CD secrets)
    Job->>GL: Reads MR metadata, bot threads, hidden state & target-branch ai-review-rules.yaml
    Job->>Job: Evaluates Gate Policy (enabled, external_processing, latest SHA, fork)
    alt Skip review (disabled, forbidden, older commit, or fork)
      Job-->>GL: Exit 0 (pipeline passes, reason logged)
    else Review required (full review or re-review)
      Job->>GL: Clones MR privately (GITLAB_READ_TOKEN or GITLAB_API_TOKEN) & reads pipeline reports
      alt Secret Detection report ran but is unreadable
        Job-->>GL: Posts warning (never sends unscanned code), exit 2 (warning)
      else Ready to review
        Job->>Job: Redacts detected secrets ([REDACTED: rule]), filters & compresses diff
        Job->>LLM: Triage (1 call), Review agent loop (+ helper agents), Verify
        LLM-->>Job: Confirmed findings & open-finding recheck results
        opt New human replies or thread resolutions exist
          Job->>LLM: Judge replies (1 small call)
          LLM-->>Job: Accept or reject judgments
        end
        Job->>GL: Single batch: new threads, replies, resolves/reopens, summary note (or draft state if clear)
        Job-->>GL: Exit 0 (pass/advisory), 1 (blocking finding open), or 2 (partial/reviewer error)
        GL-->>Dev: Sends 1 review notification & pipeline status (pass, fail, or warning)
      end
    end
  end
```

#### Tier 2: The CI job submits a gate check and waits while the Review Service runs the review.

```mermaid
sequenceDiagram
  autonumber
  actor Dev as Developer
  participant GL as GitLab
  participant Job as ai-review CI Job
  participant API as Review Service API (HTTPS/TLS)
  participant Sup as Supervisor & SQLite DB
  participant P as Isolated Review Process
  participant LLM as Model Provider

  Dev->>GL: Pushes commits to MR branch
  Note over GL: Runs secret_detection & analyzers first (job omitted if ai-review::skip)
  GL->>Job: Starts ai-review job (no secrets, only AI_REVIEW_SERVICE_URL & OIDC ID token)
  Job->>API: POST /v1/projects/{project_id}/merge-requests/{mr_iid}/gate-checks (Bearer ID token)
  API->>GL: Verifies OIDC signature/issuer/project & reads MR, threads, state, target ai-review-rules.yaml
  API->>API: Evaluates Gate Policy & checks daily token budget (with 30% headroom)
  alt Immediate decision (disabled, forbidden, older SHA, fork on_request/off, or daily budget exhausted)
    API-->>Job: Immediate outcome (pass or warning)
    Job-->>GL: Exit 0 (pass) or 2 (warning)
  else Review queued
    API->>Sup: Enqueues review in SQLite (1 active review per MR, max concurrency.max_reviews)
    API-->>Job: Returns check_id
    par CI job waits for outcome
      loop Every 30s until completed or 2 min before CI job timeout
        Job->>API: GET /v1/gate-checks/{check_id} (supports wait param up to 60s)
        API-->>Job: Pending or final outcome (pass, block, or error)
      end
    and Service executes review
      Sup->>P: Spawns OS process (memory & /work disk limits)
      P->>GL: Clones MR privately & reads pipeline reports
      P->>LLM: Triage, Review agent loop, Verify, optional Judge replies
      LLM-->>P: Findings & judgments
      P-->>Sup: Persists each completed step checkpoint, token usage & findings in SQLite
      Sup->>GL: Single batch publish: threads, replies, resolves, summary note & hidden state
    end
    alt Outcome received before job wait cutoff
      Job-->>GL: Exit 0 (pass/advisory), 1 (blocked), or 2 (partial/service error)
    else CI job reaches 2 min before timeout while review still runs
      Job-->>GL: Exit 2 ("AI review is still running", service finishes & posts asynchronously)
    end
  end
```

#### Tier 2: Comment commands via GitLab webhooks (`/ai-review`, `/ai-review full`, `/ai-review retry`, and `/ai-review ask`).

```mermaid
sequenceDiagram
  autonumber
  actor User as Project Member
  participant GL as GitLab
  participant API as Review Service (HTTPS/TLS)
  participant Sup as Supervisor / Worker
  participant LLM as Model Provider

  User->>GL: Comments /ai-review (or full, retry, ask question)
  GL->>API: POST /v1/gitlab-events (authenticated with GITLAB_WEBHOOK_SECRET)
  API->>GL: Re-reads comment via GitLab API & checks commenter role (Developer or higher)
  API->>GL: Reads target-branch ai-review-rules.yaml (enabled & external_processing check)
  alt Unauthorized, disabled/forbidden, unknown command, or daily budget exhausted
    API->>GL: Posts refusal or status reply under the comment
  else /ai-review, /ai-review full, or /ai-review retry
    API->>Sup: Queues advisory review (never changes gate, retry resumes from SQLite checkpoint)
    Sup->>GL: Clones MR & reads pipeline reports, threads & hidden state
    Sup->>LLM: Runs review steps (triage, review, verify, optional reply judgment)
    LLM-->>Sup: Findings & judgments
    Sup->>GL: Publishes threads, replies & summary note (advisory verdict)
  else /ai-review ask (question)
    API->>Sup: Queues question (concurrency.max_questions, budget.per_question)
    Sup->>GL: Reads MR discussion (nearest comments), summary note, threads & clones MR privately
    loop Up to review.investigations.max_turns (8) rounds
      Sup->>LLM: Sends question, conversation & bounded/redacted tool results
      LLM-->>Sup: Requests read-only tools or returns final answer
    end
    Sup->>Sup: Truncates to max_answer_chars, defuses quick actions/mentions & appends AI disclaimer
        Sup->>GL: Replies under the user's comment
    end
```

For credential isolation, prompt-injection containment, and container hardening, see [Security](#security).

### Configuration model

The reviewer's settings combine three precedence layers. A lower layer can override only what the layer above permits—never installation-level models or budget limits.

```mermaid
flowchart LR
  subgraph l1["Layer 1: Installation (Operators)"]
    inst["Tier 1: Group or project CI/CD variables<br/>Tier 2: /opt/ai-review/defaults.yaml + service env<br/>Sets: model, adapter, budgets, concurrency,<br/>network.allowed_hosts, project defaults"]
  end
  subgraph l2["Layer 2: Project (Target Branch Only)"]
    proj["ai-review-rules.yaml (from MR target branch)<br/>Allowed overrides: enabled, external_processing,<br/>gate, review, components, instructions, ignore (replaces list)<br/>Cannot change: model, adapter, token/time limits"]
  end
  subgraph l3["Layer 3: Single Merge Request"]
    skip["MR label ai-review::skip<br/>Evaluated by GitLab CI job rules<br/>(omits ai-review job before it starts)"]
    cmd["Tier 2 comment commands<br/>/ai-review full (forces full review)<br/>Comment runs are always advisory"]
  end

  inst --> merge{"Merge & schema check<br/>(lower layer cannot exceed<br/>installation bounds)"}
  proj --> merge
  cmd --> merge
  merge -->|"valid"| eff["Effective review settings"]
  merge -->|"syntax/schema error<br/>in ai-review-rules.yaml"| err["Review not run<br/>Post line error, exit 2 (warning)"]
  skip -.->|"bypasses job"| omitted["No ai-review job in pipeline"]
```

|Layer	|Controlled by	 |What it sets|
|---	|---	|--- |
|Installation	|Operators running the reviewer|Model and connection settings, per-review token/time limits, daily budget (Tier 2), concurrency caps, project defaults, and whether projects are reviewed by default (Configuration).|
|Project (`ai-review-rules.yaml`)	|Repository team (via normal MRs)| On/off flag, whether code may leave the company (`external_processing`), blocking/thread severity thresholds, focus areas, repository components and dependencies, ignored paths, and plain-language team rules (Project settings: `ai-review-rules.yaml`). Cannot change the model or token/time limits.|
|Single MR	 |Anyone able to label or comment (Tier 2)| Skip AI review for this MR (`ai-review::skip` label); trigger a full advisory review (`/ai-review full` in Tier 2).|

`ai-review-rules.yaml` is always read from the MR's target branch, never the source branch. An MR cannot disable or soften the rules reviewing it; changes take effect only once merged.

Team rules (`instructions`): Plain-language engineering policies—for example, `SQL built by string concatenation is critical` or `never flag import order`. The reviewer flags breaches of a team rule even when they are not bugs, and both verification and reply evaluation enforce those exact same rules. Giving each rule a short ID (such as `SEC-1`) causes posted findings to display that rule ID.

#### Where configuration lives in each tier

**Tier 1 configuration map** (everything lives in GitLab CI/CD variables, repository files, and the dedicated runner's `config.toml`):

```mermaid
flowchart LR
  subgraph group["GitLab Group or Project: CI/CD Variables (unprotected)"]
    secrets["Secrets (Masked, env scope: ai-review)<br/>GITLAB_API_TOKEN, optional GITLAB_READ_TOKEN,<br/>AI_REVIEW_MODEL_API_KEY or cloud credentials"]
    model["Model, Limits & Logging<br/>AI_REVIEW_MODEL_ADAPTER, AI_REVIEW_MODEL,<br/>AI_REVIEW_VERIFIER_MODEL, AI_REVIEW_TRIAGE_MODEL,<br/>AI_REVIEW_MODEL_*, AI_REVIEW_MAX_*,<br/>AI_REVIEW_PROJECT_FILE, LOG_LEVEL, optional AI_REVIEW_IMAGE"]
  end
  subgraph repo["Project Repository"]
    ci[".gitlab-ci.yml (MR source branch)<br/>ai-review job, secret_detection template,<br/>AST_ENABLE_MR_PIPELINES, image, timeout, tags, needs,<br/>environment: ai-review (action: access)"]
    rules["ai-review-rules.yaml (MR target branch)<br/>enabled, external_processing, gate, review,<br/>components, instructions, ignore"]
  end
  mr["Merge Request<br/>label ai-review::skip (omits job via CI rules)"]
  toml["Dedicated Runner: /etc/gitlab-runner/config.toml<br/>tag ai-review, allowed_images, non-privileged,<br/>cap_drop ALL, no-new-privileges, limit"]

  secrets --> job["AI Review Job<br/>(GITLAB_URL & GIT_STRATEGY=none set automatically)"]
  model --> job
  ci --> job
  rules -->|"read from target branch"| job
  mr -.->|"evaluated by GitLab CI rules"| ci
  toml --> job
```

**Tier 2 configuration map** (GitLab stores only `AI_REVIEW_SERVICE_URL` and project webhooks; the Review Service holds all secrets and defaults):

```mermaid
flowchart LR
  subgraph gitlab["GitLab"]
    url["Group CI/CD Variable (unmasked, unprotected)<br/>AI_REVIEW_SERVICE_URL"]
    ci[".gitlab-ci.yml (MR source branch)<br/>ai-review job, secret_detection, AST_ENABLE_MR_PIPELINES"]
    mr["Merge Request<br/>label ai-review::skip & /ai-review comments"]
    rules["ai-review-rules.yaml (MR target branch)<br/>enabled (default false), external_processing,<br/>triggers.forks, gate, review, components, instructions, ignore"]
    hook["Project Webhooks<br/>POST /v1/gitlab-events with GITLAB_WEBHOOK_SECRET"]
  end
  toml["Dedicated Runner: config.toml<br/>tag ai-review, allowed_images, limit (e.g. 10)"]
  proxy["HTTPS Reverse Proxy / Ingress<br/>Caddyfile or K8s Ingress / ALB + TLS cert<br/>+ NetworkPolicy / firewall"]
  setup["Setup Script (setup-compose/k8s/aws.sh)<br/>state in /opt/ai-review/setup.env<br/>creates webhooks via GITLAB_MAINTAINER_TOKEN (not stored)"]

  subgraph service["Review Service Container (/data, /work, /tmp)"]
    secrets["Secret Store (secrets.provider)<br/>GITLAB_API_TOKEN, GITLAB_WEBHOOK_SECRET,<br/>optional GITLAB_READ_TOKEN, AI_REVIEW_MODEL_API_KEY<br/>(service.env, K8s Secret, Vault/OpenBao, AWS Secrets Manager)"]
    env["Environment Variables (--env)<br/>GITLAB_URL, AI_REVIEW_DEFAULTS_FILE=/config/defaults.yaml,<br/>AI_REVIEW_OIDC_ISSUER, AI_REVIEW_OIDC_AUDIENCE,<br/>AI_REVIEW_MODEL_*, LOG_LEVEL, PORT"]
    file["/opt/ai-review/defaults.yaml mounted RO at /config/defaults.yaml<br/>model, network.allowed_hosts, projects.enabled_by_default,<br/>budget, concurrency, review_process, retention, defaults"]
  end

  url --> job["AI Review CI Job"]
  ci --> job
  mr -.->|"skip label"| ci
  toml --> job
  job -->|"HTTPS + OIDC ID token"| proxy
  hook -->|"HTTPS + webhook secret"| proxy
  proxy --> svc["Review Service"]
  rules -->|"read from target branch per MR"| svc
  secrets --> svc
  env --> svc
  file --> svc
  setup -->|"--install / --upgrade"| secrets
  setup -->|"--install / --upgrade"| env
  setup -->|"--install / --upgrade"| file
  setup -->|"--webhook-group"| hook
```

## Installation

The reviewer is distributed as **source code only**: there is no prebuilt image to download. You build the reviewer image on your own infrastructure and push it to your own registry; every CI job and (in Tier 2) the Review Service runs that image. Every installation follows three steps:

1. Check the [Prerequisites](#prerequisites).
2. [Build the reviewer image](#build-the-reviewer-image) and push it to your registry.
3. Install your chosen tier: [Install Tier 1](#install-tier-1) (GitLab and a dedicated runner only) or [Tier 2](#install-tier-2) (adds the Review Service). Both guides include full GitLab preparation instructions.

### Prerequisites

**Required for both tiers:**

- **GitLab 19.4 or later**, (Free or any paid tier). The reviewer fetches pipeline analyzer reports through an API added in GitLab 19.4.
- **An account with one model provider**, used through a company contract (see [Licensing](#licensing)).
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

### Build the reviewer image

This is the first step of every installation. Authenticate to your registry (`docker login <your registry's host>`), then run from the root of the source repository:

```sh
docker build --pull --target runtime -t <reviewer image>:<image tag> .
docker push <reviewer image>:<image tag>
```

- `<reviewer image>`: the image's name in your registry, for example `registry.example.com/platform/ai-review`.
- `<image tag>`: Reviewer version tag, for example `1.0.0`.
- `--pull` fetches a fresh base image so the latest security fixes are included; `--target runtime` builds the minimal runtime image without build tools.

Log in to the registry first (`docker login <your registry's host>`). Scan the image before you use it, for
example with Trivy (`trivy image <reviewer image>:<image tag>`).

Scan the built image before deploying—for example with Trivy (`trivy image <reviewer image>:<image tag>`). You can also run `make image image-scan image-push` after setting `.env.local`, which builds, fails on any fixable `HIGH` or `CRITICAL` vulnerability, and pushes the image (see
[Building and deploying from the source with make](#building-and-deploying-from-the-source-with-make)).

The remainder of this document refers to the pushed image as `<reviewer image>:<image tag>`.

**For Tier 2, record the image digest.** The Review Service deploys images **pinned by SHA-256 digest** so the exact scanned build runs. Print the digest after pushing:

```sh
docker inspect --format '{{index .RepoDigests 0}}' <reviewer image>:<image tag>
```

It prints one line, `<reviewer image>@sha256:<digest>`, for example
`registry.example.com/platform/ai-review@sha256:3e74…4c21` which you pass to `--image` in the Tier 2 setup script. Inspecting the registry-qualified name ensures the output starts with your registry host; a bare name (`ai-review@sha256:…`) exists only on the local machine and works solely for Docker Compose on that same host.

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

Open a merge request in the project. The ai-review job runs after secret_detection, logs each step and final verdictverdict (see [What the job log shows](#what-the-job-log-shows)),and posts inline threads plus an AI review summary note for any open findings. If anything goes wrong, check the job log and [Troubleshooting](#troubleshooting). To inspect the effective settings resolved for an MR, run `ai-review config show --project <group of your project>/<name of your project> --mr <MR number>` with the reviewer  image
(see [Command reference](#command-reference)).

### Install Tier 2

Tier 2 adds the centralized **Review Service**. After preparing GitLab and a dedicated runner, **one setup script** automates the rest: generating `defaults.yaml`, saving secrets in your platform's store, launching the service, and creating project webhooks for comment commands. Three platform scripts are included: `setup-compose.sh` (single machine with Docker Compose), `setup-k8s.sh` (Kubernetes with Helm), and `setup-aws.sh` (Amazon EKS). The same script later handles upgrades (`--upgrade`) and removal (`--uninstall`). Follow Steps 1–10 in order because each builds on the previous steps.

#### Tier 2, Step 1: Check prerequisites

Verify both shared and Tier 2 [Prerequisites](#prerequisites), build and push `<reviewer image>:<image tag>`, and note its SHA-256 digest ([Build the reviewer image](#build-the-reviewer-image)).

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
docker run --rm -v "$PWD:/out" --user "$(id -u):$(id -g)" <reviewer image>:<image tag> \
  ai-review deploy-files --output /out/ai-review-setup
cd ai-review-setup/setup
```

The extracted folder contains `setup/` (the scripts), `compose/` (Docker Compose bundle), `and helm/ai-review/` (Helm chart). In the source repository, the same scripts live in `deploy/setup`. Run `./setup-compose.sh --help` (or `setup-k8s.sh` / `setup-aws.sh`) to list every option.

#### Tier 2, Step 5: Run the setup script

With `--install`, the setup script performs six actions

1. Creates `/opt/ai-review` (requesting `sudo` once)—the standard host directory holding the service's operator files.
2. Writes and validates `/opt/ai-review/defaults.yaml` from the image template for your chosen adapter and model. If the file already exists, it asks before overwriting (keeping it untouched when non-interactive). The scripts never delete `defaults.yaml`.
3. Stores secrets in your platform's store: `/opt/ai-review/service.env` (mode `0600`) for Docker Compose, Kubernetes Secret `ai-review-env` for Helm, or AWS Secrets Manager on EKS.
4. Starts the service, waits for readiness, and checks that every secret loads properly.
5. With `--webhook-group`, creates per-project webhooks for comment commands (Step 9).
6. Saves non-secret flags to `/opt/ai-review/setup.env` so later `--upgrade` and `--uninstall` runs reuse them automatically.

**Secrets input:** Export secrets as environment variables rather than passing them on the command line (where other users on the host could read them); any unset required secret is prompted interactively without echoing input:

| Variable | Required | Value |
|---|---|---|
| `GITLAB_API_TOKEN` | yes | Bot user's `api`-scoped token from Step 2 |
| `AI_REVIEW_MODEL_API_KEY` | provider-dependent | Provider API key (not needed for Bedrock, Vertex AI, or Azure OpenAI with Microsoft Entra ID) |
| `GITLAB_READ_TOKEN` | no | Bot user's `read_repository`-scoped token from Step 2 |
| `GITLAB_WEBHOOK_SECRET` | no | Shared secret sent with GitLab comment webhooks (auto-generated if omitted) |
| `GITLAB_MAINTAINER_TOKEN` | with `--webhook-group` | Your own api-scoped token with Maintainer role on the projects; used only to create webhooks and **never stored** |

**Options for generating** `defaults.yaml` (used only at `--install`; afterward, edit `/opt/ai-review/defaults.yaml` directly):

| Option | Required for| Value |
|---|---|---|
| `--adapter` | All installs | `anthropic`, `openai`, `gemini`, `bedrock`, `azure_openai`, `vertex` or `openai_compatible` |
| `--model` | All installs | Primary review model ID |
| `--verifier-model` | Optional | Verification model ID. Default: `--model` |
| `--region` | `bedrock`, `vertex` | AWS region (Bedrock) or Google Cloud location, e.g., `europe-west4` or `global` (Vertex AI)|
| `--endpoint-host` | `azure_openai`, `openai_compatible` | Endpoint hostname, e.g. `myresource.openai.azure.com` |
| `--context-window` | `openai_compatible` | Context window of the hosted model in tokens |

Pass plain service environment variables using repeatable `--env NAME=value` options—for example
`--env AI_REVIEW_MODEL_BASE_URL=https://myresource.openai.azure.com` (`azure_openai`, `openai_compatible`) or
`--env AI_REVIEW_MODEL_PROJECT=<project id>` (`vertex`). See [Environment variables](#environment-variables) for the complete list.

##### On a single host with Docker Compose

Run on the service's Linux host:

```sh
export GITLAB_API_TOKEN=<the bot's api token>          # or leave these out and type them when asked
export AI_REVIEW_MODEL_API_KEY=<the provider's key>
./setup-compose.sh --install --image <reviewer image>@sha256:<digest> \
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
./setup-k8s.sh --install --image <reviewer image>@sha256:<digest> \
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
./setup-aws.sh --install --image <reviewer image>@sha256:<digest> \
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
curl -fsS https://<the service's host name>/readyz        # {"status":"ready"}
```

If `/readyz` does not return `{"status":"ready"}`, inspect the logs (`cd /opt/ai-review && docker compose logs ai-review` or `kubectl -n ai-review logs deploy/ai-review`) and see [Installation and service issues](#installation-and-service-issues).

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

- [ ] `curl -fsS https://<the service's host name>/readyz` answers `{"status":"ready"}`.
- [ ] The script ended with `secrets (…): … ok` for every secret.
- [ ] An MR in an enabled project runs the `ai-review` job; its log ends with the verdict, and the MR gets threads and the **AI review** comment if anything is open.
- [ ] The comment `/ai-review` on that MR reviews it again.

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

Do Tier 2, step 4 and step 5 using the values recorded in Migration Step 2, pinning the same reviewer image by digest (`docker inspect --format '{{index .RepoDigests 0}}' <reviewer
image>:<image tag>`), and passing `--webhook-group` to enable comment commands.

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

**Tier 2.** 

All operator-managed files live in `/opt/ai-review` on the setup machine and in your secret store. Apply any change by running your setup script with `--upgrade`, which validates `defaults.yaml`, applies updates, and restarts the service (in-flight reviews resume from their last completed step):

| To change | Do, then `--upgrade` |
|---|---|
| The settings (model, budgets, project defaults) | Edit `/opt/ai-review/defaults.yaml` then run `--upgrade`|
| Reviewer image | `--image <reviewer image>@sha256:<new digest>` |
| A secret | Export the updated environment variable (e.g. `GITLAB_API_TOKEN=<new token>`) for the run |
| An environment variable | `--env NAME=value` |
| Another option of `--install` | Pass it again (`--port`, `--host`, `--values`, …) |

Also update the image version in your projects' `.gitlab-ci.yml` (`image: name`: or `AI_REVIEW_IMAGE`) to match the service— `--upgrade` does not modify project repositories.

A new version may drop or rename a setting. Then `--upgrade` stops before it changes anything and names the line,
for example `defaults.yaml line 50: 'triggers.pipeline' is not a known setting`. Compare your file with a fresh
one (`ai-review config init`, see [Write the file](#generate-the-file)), delete or change the lines named, and run `--upgrade` again.

**Backups:** Snapshot the `ai-review-data` volume  (Docker Compose) or the `ai-review` PersistentVolumeClaim (Helm). Because each MR's review state is stored in GitLab, a fresh service instance can continue reviewing without the old database.

**Uninstall:** Run  `./setup-compose.sh --uninstall` (or `setup-k8s.sh`, `setup-aws.sh`). It deletes webhooks it created, stops and removes the service and its secrets, and preserves `/opt/ai-review/defaults.yaml` and the data volume (printing removal commands). Finally, delete the group CI/CD variable `AI_REVIEW_SERVICE_URL`.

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

**Limits** (see [Token and time budgeting](#token-and-time-budgeting))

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
| `LOG_LEVEL` | Job log detail: `INFO` logs every review step and model call with tokens and requested tools ([example](#what-the-job-log-shows)). `WARNING` or `ERROR` prints only verdicts and problems; DEBUG adds every HTTP request to GitLab and the model | `INFO` |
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

**`budget`**: token and time limits (see [Budgeting](#token-and-time-budgeting)).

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
| Accept a finding (wrong, or a risk you accept) | Reply why in its thread, then rerun the pipeline ([The finding is wrong](#c-disputing-a-finding-or-accepting-a-risk)) |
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



## Using AI Code Review in merge requests

This section walks through one merge request from opening until merge. You need nothing installed locally—everything happens directly inside GitLab.

### Opening a merge request

When you open an MR, GitLab starts a merge request pipeline containing your project's normal jobs alongside two jobs used by the reviewer: `secret_detection` (GitLab's built-in scan for credentials in the diff) followed by `ai-review`..

- Draft MRs are reviewed like any other MR so early issues are cheaper to fix.
- Applying label `ai-review::skip` omits the `ai-review` job completely; removing the label restores reviews on the next pipeline.
- The job runs only in **merge request pipelines**. A pipeline that runs for a branch without an MR has no
  `ai-review` job.
- Only one `ai-review` job runs per MR at a time: if you push twice quickly, the second job waits for the first.

### 2. The job decides whether to review

Before spending tokens, the job evaluates four checks in order:

|Check	|Action	 |Job result	 |Message (job log; Tier 2 also posts errors to the MR) |
|---	|---	|---	|--- |
|Project has not enabled AI review, or sets `external_processing: forbidden`|	No review|	Passes|	`AI review is not enabled for this project` / `is not allowed for this project`|
|Pipeline is not for the MR's latest commit (you pushed again)|	No review (newer pipeline decides) |	Passes|	`This pipeline is not for the MR's latest commit; the newer pipeline decides`|
|MR comes from a fork|	Follows `triggers.forks` (9. Merge requests from forks)|	Passes|	`MRs from forks are reviewed on request …`|
|Anything else|	Reviews every time|	Passes or fails by verdict ||

Whether a project is enabled comes from `ai-review-rules.yaml` on the MR's target branch: committing the file in the MR itself takes effect only after it is merged..

Review type selected:

- **First review** Reads the whole MR from where its branch diverged from the target branch.
- **Every later review** Reads only commits pushed since the last review plus each open finding with surrounding code—earlier reviewed parts are not paid for again.
- **After a rebase or a force-push** Because the last reviewed commit no longer exists, the MR receives a full review.
- **A rerun or Retry of the job on a commit already reviewed** Re-reviews the same commits as the last review, rechecks every open finding, and judges new human thread replies without blindly reusing earlier conclusions.

### 3. Running the review

The job runs the workflow detailed in [How it works](#how-it-works) cloning privately, shrinking the diff, triaging, inspecting via the agent loop, verifying every finding, and judging replies. A typical review takes a few minutes (in Tier 2, the CI job waits while the service does the work).

#### What the job log shows

At default `LOG_LEVEL` (`INFO`), the job writes one line per step and one line per model call showing scope, tools requested, token counts, prompt-cache hits, and the final verdict. Example re-review after a push with two replies to judge:

```
ai-review: reviewing !4 at 78788f34 with <model> (time limit 30m)
ai-review: prepare — 12 changed files since the last review, +340 -20 lines; 2 open findings to recheck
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
ai-review: verify — 4 confirmed, 2 rejected; earlier findings: 1 still present, 1 fixed; 3.1k input, 420 output tokens
ai-review: replies call 1 — 2.2k input, 90 output; submits
ai-review: replies — 2 threads judged: 1 accepted, 1 resolved without a reason; 2.2k input, 90 output tokens
ai-review: publish — 4 new threads, 1 fixed, 1 accepted, 1 reopened (reason asked), summary updated
ai-review: done in 3m12s — 64.6k input (33.7k cached), 3.1k output tokens in all
ai-review: re_review — ❌ 1 blocking issue — pipeline failed (gate.mode: blocking, gate.fail_on: high)
```

- **prepare**: Files changed in the review range (whole MR, commits since last review, or last review's commits again), target-branch merge-only files excluded, open findings queued for recheck, and placeholder secrets suppressed.
- **filter**: Files sent to the model versus noise excluded (lock files, generated/minified files, etc.).
- **triage**: Files slated for close reading versus trivial files skipped.
- **review**: Candidate findings, model calls, helper investigations, plus "stopped early" or "not read" notices if a limit was hit.
- **verify**: Confirmed vs. rejected candidates, and updated outcomes for earlier findings (still `present`, `fixed`, `obsolete`, or `placeholder`).
- **replies**: Threads with new human replies or resolutions and whether reasons held (shown only when applicable).
- **publish**: New threads opened, existing threads answered (`fixed`, `obsolete`, `reappeared`, `placeholder`, `accepted`, `reopened`, or `answered`), and `summary updated` or `nothing open, so no summary note`.
- **done**: Total duration and token counts (one token ≈ four characters).
- **call**: Individual model request with tokens, prompt-cached input (`cached` see [Token and time budgeting](#token-and-time-budgeting)), tools requested, or `submits` when returning the step's output.
- **The last line**: Review mode (`full_review`, `re_review`, or skip reason) and the verdict.

Log lines never contain source code, finding text, tool arguments, or secrets. Set `LOG_LEVEL` to `WARNING` to print only verdicts and problems; in Tier 2, the Review Service logs the same lines as JSON.

### 4. Review results in the merge request

When finished, the MR receives one batch of updates (producing a single notification):

- **Inline threads:** Every finding at or above `gate.fail_on` (default `high`) always gets a thread; non-blocking findings at or above `review.severity_threshold` get threads up to `review.max_inline_comments` (default 15) open threads; findings below the threshold appear in the summary note only ([What you see in a merge request](#what-you-see-in-a-merge-request)).
- **Summary note:** Present while any issue remains open (or when warning about partial coverage or missing Secret Detection), listing open issues, unread/excluded files, and the verdict.
- **Verdict and pipeline status:**

| Verdict | Meaning | The pipeline |
|---|---|---|
| ❌ N blocking issue(s) — pipeline failed | A finding at or above `gate.fail_on` is open | Fails |
| 💬 Findings posted; none blocks the pipeline | Findings were posted, none at or above `gate.fail_on` | Passes |
| ✅ No findings at or above … | Nothing worth a thread | Passes |
| 💬 Advisory review | A review that never blocks: a fork MR, or a comment command | Passes |
| ◐ Partial review … | The review could not read everything ([When the review could not finish](#7-when-the-review-could-not-finish-everything)) | Fails if it found a blocking issue; otherwise passes with a warning |
| ⚠️ … | A problem of the reviewer itself ([Troubleshooting](#troubleshooting)) | Passes with a warning |

With `gate.mode: advisory`, findings are posted without ever failing the pipeline. Whether open non-blocking threads prevent merging is controlled by GitLab's own project setting **All threads must be resolved** (**Settings → Merge requests**), not by AI Code Review.

### 5. Responding to findings

Every finding asks you either to fix the code or to explain why no fix is needed. The reviewer acts on your response during its next review—the next push pipeline, a rerun of the `ai-review` job, or in Tier 2 the comment `/ai-review`.

![Findings](./static/findings.png)

#### A. Fixing the problem

Push the fix. The next pipeline reviews your new commits and rechecks the finding against both the commit where it was originally raised and where that code lives now. If the problem is gone, the reviewer replies ✅ **Fixed in** `<commit>`., resolves the thread, and removes the finding from the summary note. If the problem remains (the fix missed it or the code only moved), the thread stays open and keeps blocking. Once no blocking findings remain, the gate clears and the job passes; once nothing at all remains open, the summary note is deleted.

#### B. Removing or rewriting the affected code

When you delete or rewrite the code the finding was about, the reviewer replies **No longer applies: the code was changed or removed in** `<commit>`. and resolves the thread. If the new code introduces a different bug, it opens as a new finding with its own thread.

#### C. Disputing a finding or accepting a risk

Reply in the thread explaining **why** no fix is needed, then resolve the thread (or leave it open—both work) and trigger another review by pushing, rerunning `ai-review`, or commenting `/ai-review` (Tier 2).

The reviewer weighs your reply against the finding, code, and team rules:

- **Your reason holds:** The bot replies `👍 Accepted: …`, resolves the thread, and suppresses the finding for the rest of the MR; it no longer blocks.
- **Your reason does not hold:** The bot explains why (`↩️ The reason given does not hold. …`), leaving an open thread open or reopening one you resolved (`↩️ Reopened: …`); the finding still blocks.
- **You still disagree:** Resolve the thread a second time. The finding is then accepted automatically—the reviewer argues only once, giving humans the final word while preserving your named resolution in the MR for human reviewers to inspect.

Valid reasons explain why the issue is not real (`this value is test data`, `this path cannot be reached because …`), identify where it is handled instead (`the caller checks this in validate()`), or cite an intentional trade-off allowed by team rules. Dismissals like `Later`, `not important`, or `out of scope` do not hold for critical or high findings. Each reply is judged once (re-evaluated only after someone posts another reply), using one small model call per review only when new replies exist.

#### D. Resolving a thread without a reply

Because the reviewer cannot tell an intentional override from an accidental click, resolving a thread without a reply causes it to reopen with: `↩️ Reopened: please reply why this finding needs no fix, then resolve the thread.` This repeats every time the thread is resolved without a comment; add your explanation as described in C.

#### E. Replying without giving a reason

Questions (`why is this a problem?`), promises (`will fix`), or `thanks` are not reasons to dismiss a finding; the reviewer ignores them and keeps the thread open. To ask the AI questions about the MR, use `/ai-review ask` in Tier 2 ([Comment commands](#8-tier-2-comment-commands)).

#### F. Deleting a thread

Deleting a finding thread accepts the finding immediately because nothing remains to reopen. Prefer C so an audit trail of the reason remains visible.

#### G. Reintroducing a fixed problem

If a later commit reintroduces a problem previously marked fixed, the reviewer replies **⚠️ Reappeared in** `<commit>`. in the same thread and reopens it, blocking again if its severity qualifies.

#### H. Secrets in the change

GitLab Secret Detection flags values shaped like keys or passwords. AI Code Review turns each real match into a **critical finding** naming the file, line, and rule without ever sending the secret value to the model. Remove the secret from your code and **rotate it immediately**—because it entered Git history, treat it as leaked.

Obvious placeholder values are suppressed automatically when they contain markers like `EXAMPLE`, `FAKE`, `DUMMY`, or `TEST`, a run of six sequential or repeated characters (`ABCDEF`, `123456`, `XXXXXX`), a pattern repeated three times (`SECRETSECRETSECRET`), or an inline marker on the line (`# a fake token, placeholder, not a real key`). Suppressed placeholders are counted in the job log (`placeholder secrets not raised: 2`) and omitted from the MR. If real test data does not match those heuristics, reply in its thread as in C..

#### I. Binary files in the change

Any binary file added or modified by the MR (images, archives, compiled binaries) cannot be reviewed by either humans or models, so the reviewer flags it as a **critical finding** requiring human confirmation. If the binary belongs in the repository (such as a logo or test fixture), reply why and resolve the thread as in C.

### 6. Pushing additional commits

Every push starts a new pipeline reviewing only the new commits ([what kind of
review](#2-the-job-decides-whether-to-review)). Files modified solely because the target branch was merged into your MR are excluded because they were already reviewed in their own MRs. Existing threads are updated in place without duplicates, the gate follows the latest review, and any pipeline for an older commit skips review once you push again (if it starts or clones after the push) so the newer pipeline decides.

### 7. When the review could not finish everything

#### Token or time limit reached

A review reaching its input token, output token, or time cap ([Token and time budgeting](#token-and-time-budgeting)) stops reading, verifies findings collected so far, and posts them; unverified candidates are discarded. The summary note explicitly lists unread files—for example: ◐ Partial review: the 300 k-token limit was reached. Not read closely: `src/importer.py`, `src/export.py`. The next review reads them.

If the partial review found any blocking issue, the pipeline fails as usual. Otherwise, the job passes **with a warning** and leaves the gate unchanged (a partial review cannot clear a blocked gate). Unread files are remembered and read in full on the next review even without new commits, so rerunning the job (or commenting `/ai-review retry` in Tier 2) completes coverage. If this occurs frequently, split large MRs or ask operators to raise the limits.

#### Merge request too large to read at once

When even the compressed diff exceeds the model's context budget, AI Code Review never splits the MR into isolated slices reviewed separately (since bugs often cross files). It reads as many of the riskiest files whole as fit and posts `◐ Partial review: the merge request is too large to read whole. Not read closely: …`. The next review reads the rest; better long-term fixes are splitting the MR or selecting a model with a larger context window.

#### Secret Detection did not run

Without the `secret_detection` job (missing from `.gitlab-ci.yml`, or missing `AST_ENABLE_MR_PIPELINES: "true"`), the review still runs without redaction and warns in the summary note: `⚠️ Secret detection did not run before this review: the code was sent to the model unscanned.` If `secret_detection` did run but its report cannot be read (expired, too large, or not valid JSON), the review **does not run at all** so code is never sent unscanned accidentally—rerun the pipeline so Secret Detection runs again.

#### Model provider, GitLab, or reviewer failure

If the provider is unavailable, repeatedly rate-limits requests, exhausts its quota, or GitLab fails to respond, the MR displays a `⚠️ …` message naming the failure and step, and the job passes with a warning without altering the gate. Retry the job later; in Tier 2, `/ai-review retry` resumes after the last completed step rather than restarting.

#### Tier 2: CI job timeout reached

The CI job waits for the Review Service until 2 minutes before its own `timeout`, then exits with a warning (`AI review is still running`). The Review Service finishes in the background and posts its threads and summary note once done. To update the pipeline's verdict, click Retry on the job: the new job waits for that active review to finish and then evaluates the commit again.

#### Tier 2: Daily token budget exhausted

When the organization's daily token cap is used up, the MR displays `⏸ AI review not started: today's token budget is used up. It resets at …` and the job passes with a warning. Rerun after the reset time or ask operators to raise `budget.daily`.

### 8. Tier 2: Comment commands

In Tier 2 deployments with webhooks configured, project members with the Developer role or higher can trigger commands via MR comments. Reviews started by comments never block and never change the gate—only the pipeline sets the gate (retry the `ai-review` job to update it).

| Comment | What it does |
|---|---|
| `/ai-review` | Reviews commits since the last review and rechecks open findings. Without new commits, re-reviews the last review's changes and judges new human thread replies |
| `/ai-review full` | Runs a full review across the whole MR |
| `/ai-review retry` | Resumes the last failed or partial review where it stopped |
| `/ai-review ask <question>` | Answers a question from the MR's code, summary note, threads, and earlier discussion directly under your comment. For example `/ai-review ask is this migration reversible?` |

Answers to `/ai-review ask` use the same read-only repository tools and end with: `🤖 AI answer () — it can be wrong; check before you rely on it.`

### 9. Merge requests from forks

A fork's pipeline executes the fork's own `.gitlab-ci.yml`, which the fork author controls, so fork reviews never block. Tier 1 does not review fork MRs (fork pipelines receive no masked secrets). In Tier 2, behavior follows `triggers.forks: on_request` (default, a member with Developer role comments `/ai-review`), auto (every pipeline gets an advisory review), or off (never reviewed).

### 10. Merging

Once the gate is clear, the `ai-review` job passes and AI Code Review places no further restriction on merging. Open threads for non-blocking findings stay visible for human reviewers to weigh. AI Code Review is a first reviewer, never a substitute for an engineer who understands the change's purpose.

## Troubleshooting

### Where to look

1. **The merge request.** Read the summary note's verdict or any `⚠️ …` banner above it for a plain-language summary.
2. **The ai-review job log.** The final line shows the verdict or error—including a reference ID for internal failures—and default `LOG_LEVEL=INFO` logs every step ([What the job log
   shows](#what-the-job-log-shows)).
3. **Tier 2 service logs.** Structured one-JSON-object-per-line logs mirroring the step lines:

   ```sh
   cd /opt/ai-review && docker compose logs -f ai-review          # Docker Compose
   kubectl -n ai-review logs -f deploy/ai-review                   # Kubernetes
   ```

   Run `docker compose` in `/opt/ai-review`: elsewhere it answers `no configuration file provided`. To find one
   error, search for the reference the MR or the job log gave: `docker compose logs ai-review | grep <reference>`.
4. **Effective MR settings.** `ai-review config show --project <group>/<project> --mr <MR number>`
   ([Command reference](#the-ai-review-command)).

### Problems in a merge request

| What you see | Why | What to do |
|---|---|---|
| The pipeline has no `ai-review` job | The pipeline is not a merge request pipeline (the job runs only in those); the MR has the label `ai-review::skip`; or the job is not in the `.gitlab-ci.yml` of the MR's branch | Open an MR for the branch, remove the label, or add the job ([Install Tier 1, step 5](#tier-1-step-5-add-the-ai-review-job-to-your-project)) |
| The job stays **pending** | No online runner has the runner tag `ai-review` | Register one ([step 3](#tier-1-step-3-register-a-dedicated-runner)); a runner registered without `sudo` stays offline |
| The job fails at once: "not present on list of allowed images" | The runner's `allowed_images` does not allow this image (a new image tag or registry) | Fix `allowed_images` in the runner's `config.toml` |
| The job passes with "AI review is not enabled for this project" | The project has no `enabled: true` on its target branch (Tier 2 default), or has `enabled: false` | Add `enabled: true` to `ai-review-rules.yaml` and merge it into the target branch ([Project settings](#project-settings-ai-review-rulesyaml)) |
| The job passes with a warning (orange) | A problem of the reviewer, not of your code | Read the message ([Messages](#messages-in-the-mr-and-the-job-log)) |
| The job passes, but there are no threads | Nothing was found at or above `review.severity_threshold`, or only findings that fit in the summary note | Nothing to do. Lower `review.severity_threshold` to see more |
| The summary note disappeared | Nothing is open any more: the reviewer deletes it on purpose | Nothing |
| The pipeline fails on a binary file | A binary file is a critical finding: nobody can review it | If it belongs there, reply why in its thread and resolve it ([I](#i-binary-files-in-the-change)) |
| The pipeline fails on a secret that is test data | It does not look like a placeholder | Reply in its thread that it is test data and resolve it ([H](#h-secrets-in-the-change)) |
| I replied why, but the pipeline still fails | Replies are judged at the next review | Rerun the `ai-review` job ([C](#c-disputing-a-finding-or-accepting-a-risk)) |
| The thread I resolved was reopened | No reason was given, or the reason did not hold | Reply with a reason; if you still disagree after the reviewer's answer, resolve it again ([C](#c-disputing-a-finding-or-accepting-a-risk), [D](#d-resolving-a-thread-without-a-reply)) |
| A thread marked fixed was reopened, "⚠️ Reappeared" | A later commit brought the problem back | Fix it again ([G](#g-reintroducing-a-fixed-problem)) |
| A change of `ai-review-rules.yaml` has no effect | The file is read from the MR's target branch, not from the MR | Merge the change first; check it with `ai-review config validate` |
| The review is partial | A token or time limit, or an MR too large to read at once | [When the review could not finish](#7-when-the-review-could-not-finish-everything) |
| "This pipeline is not for the MR's latest commit" | You pushed again; the newer pipeline reviews | Nothing |
| `/ai-review` comments do nothing | Tier 2: the project has no webhook, or GitLab may not call the service's address | See [Installation and service problems](#installation-and-service-issues) |

### Messages in the MR and the job log

A failure of the reviewer itself never fails the pipeline: the job exits with code 2 (allowed to fail), passing the pipeline with a warning and preserving the gate state. The next pipeline or Retry asks again.

| Message starts with | What happened | What to do |
|---|---|---|
| ❌ … blocking issue … pipeline failed | Blocking findings are open | Fix them and push, or reply why in the threads you dispute and rerun the pipeline |
| 💬 Findings posted; none blocks | Findings were posted, none blocks | Read the threads; fix them, or reply why in them |
| ✅ No findings at or above … | Nothing important found | Nothing |
| 💬 Advisory review | A review that never blocks: `gate.mode: advisory`, a fork MR, or a review on request | Read the threads |
| ◐ Partial review: the … limit was reached | The review used its token or time limit; what it found so far is posted, and the message lists what it did not read | Tier 2: `/ai-review retry`. Tier 1: rerun the job. Or raise the limit |
| ◐ Partial review: the merge request is too large | The change does not fit the model at once; the riskiest parts were reviewed | Split the MR, or use a model with a larger context window |
| ⚠️ AI review could not finish: the model provider … was unavailable | The provider failed several times in a row | Retry later: Retry on the job, or `/ai-review retry` (Tier 2) |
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
| ⚠️ AI review stopped 2 minutes before the CI job's time limit | Tier 1: the job stopped itself so a timeout cannot fail the pipeline | Rerun, or raise `timeout` in the AI review job |
| AI review service is unreachable | Tier 2: the CI job could not reach the service | Retry when the service is back; operators check `/readyz` |
| AI review is still running | Tier 2: the job's time ran out, the review goes on in the service | Its threads and summary note appear when it has finished. Retry the job to set the pipeline's result: the new job waits for that review, then reviews the commit again |
| AI review is not enabled / not allowed for this project | `enabled: false`, or `external_processing: forbidden` (Tier 2 also: not enabled by default) | Change `ai-review-rules.yaml` on the target branch if you want reviews |
| This pipeline is not for the MR's latest commit | A newer commit's pipeline decides | Nothing |
| MRs from forks are reviewed on request / are not reviewed | A fork MR (see [MRs from forks](#9-merge-requests-from-forks)) | A member comments `/ai-review` (Tier 2) |
| Only members … with the Developer role … can use the commands | A comment command from someone without the Developer role | A project member comments instead |
| Unknown `ai-review` command / Nothing to retry / already running / This MR changed | A comment command that cannot run now; the message lists the commands | As the message says |
| ⚠️ The AI could not answer this question | A question could not be answered; the reason is given | Ask again later; give the reference to the operators if it repeats |

Messages never include secrets, code, or raw internal stack traces; use the reference ID to locate full diagnostics in the job log (Tier 1) or service log (Tier 2).

### Installation and service issues

| Symptom | Cause and fix |
|---|---|
| `AI_REVIEW_MODEL_ADAPTER is not set` or `AI_REVIEW_MODEL is not set` in the job log | Tier 1 has no default model: set the [CI/CD variables](#4-tier-1-step-4-configure-cicd-variables). Check they are not **Protected** |
| `AI_REVIEW_MODEL_… is not set (needed by the … adapter)` | The chosen adapter needs that variable (see the table in [step 4](#4-tier-1-step-4-configure-cicd-variables)) |
| `AI_REVIEW_MODEL_… does not apply to the … adapter` | Delete that variable, or set the adapter it belongs to |
| `GITLAB_API_TOKEN is not set` | The variable is missing, or **Protected** while the MR's branch is not |
| The runner stays offline in GitLab | It was registered without `sudo`, into `~/.gitlab-runner/config.toml`, which the runner service never reads. Move its section into `/etc/gitlab-runner/config.toml` ([step 3](#tier-1-step-3-register-a-dedicated-runner)) |
| The job says the service is unreachable | Tier 2: `AI_REVIEW_SERVICE_URL` is wrong, or the runner cannot reach the service. Try `curl <AI_REVIEW_SERVICE_URL>/readyz` from the runner's machine |
| The service exits at once with `sandbox: runs as root` or `runs with group root` | Run the container as user and group 10001 |
| `sandbox: has Linux capabilities` | Drop all capabilities; never run it privileged |
| `sandbox: may gain privileges` | Set `allowPrivilegeEscalation: false` (Kubernetes) or `no-new-privileges` (Docker) |
| `sandbox: runs without seccomp` | Use the default seccomp profile (`RuntimeDefault`) |
| `sandbox: its root filesystem is writable` | Make the root filesystem read-only and mount `/tmp`, `/work` and `/data` |
| `AI_REVIEW_DEFAULTS_FILE is not set` or `'model' is required` | Tier 2: the settings file is missing or has no model. Write it with `ai-review config init` and give it to the service |
| `--upgrade` stops with `defaults.yaml line …: '…' is not a known setting` | The new version no longer has that setting. Delete the line (or change it as the version's [CHANGELOG](CHANGELOG.md) says) in `/opt/ai-review/defaults.yaml` and run `--upgrade` again. For example, the settings `triggers.pipeline` and `triggers.review_drafts` were removed: every pipeline reviews, and drafts are reviewed like any MR |
| `… points to …, which is not in network.allowed_hosts` | Tier 2: add the model endpoint's host to `network.allowed_hosts` |
| `secrets (…): <name> …` when the service starts | A secret is missing, cannot be read, or is set twice. Run `ai-review secrets check` in the container ([Command reference](#the-ai-review-command)) |
| `docker compose up` fails with `failed to bind host port 127.0.0.1:8080/tcp: address already in use` | Tier 2 with Docker Compose: another program on the machine listens on port 8080, for example a GitLab installed on the same machine. Run the setup script's `--upgrade` with a free port, for example `--port 8090`, and point the reverse proxy at `127.0.0.1:8090` |
| A new image pushed under an image tag that was used before does not run | Docker Compose and Kubernetes nodes start the copy of that tag they pulled before, and do not pull it again. Install by digest (`--image <reviewer image>@sha256:<digest>`, [Build the reviewer image](#build-the-reviewer-image)), or give each build its own image tag |
| `docker compose …` answers `no configuration file provided` | It runs outside `/opt/ai-review`. `cd /opt/ai-review` first |
| `/readyz` answers 503 | The service is starting or stopping; its log says which |
| CI jobs get 401 from the service: `The ID token was not issued by …` | The service checks ID tokens against `GITLAB_URL`. If it reaches GitLab at another address than GitLab's own (`external_url`), for example an IP address in WSL, set `AI_REVIEW_OIDC_ISSUER` to GitLab's own address: `curl <GITLAB_URL>/.well-known/openid-configuration` prints it as `issuer` |
| CI jobs get 403 from the service: `The ID token is for another project` | The job asked about an MR of another project. Each project's job may ask only about its own MRs |
| `/ai-review` comments do nothing | The project has no webhook (the setup script's `--webhook-group`, then `--upgrade` for projects added since), or GitLab may not call private addresses (see [Tier 2, step 9](#tier-2-step-9-configure-comment-commands-webhooks)) |
| `ai-review config validate` lists problems | Each line names the file, the line and the setting. A value that looks like a secret is refused: put the secret in an environment variable and name it in an `_env` setting |

## Security

AI Code Review reads untrusted code pushed to branches, sends relevant excerpts to an AI model outside your network (unless self-hosted), and writes to GitLab using its own token. Each boundary carries distinct risks; this section explains what is protected, how it is protected, and what remains outside the reviewer's enforcement scope.

### What leaves your network

Only the MR diff, surrounding repository code requested via read-only tools, the MR title and description, replies in bot threads, `/ai-review ask` questions, and pipeline analyzer findings are transmitted—never other repositories, CI/CD variables, or tokens. That data travels strictly to the installation's single configured model endpoint. Choose a commercial contract ensuring your code is not used for training and meets your retention and residency needs ([Licensing](#licensing)), or run a self-hosted `openai_compatible` server to keep all data inside your network.Projects whose code must never leave the company set `external_processing: forbidden` in `ai-review-rules.yaml`, preventing review through any path. In Tier 2, the service additionally refuses any model address whose hostname is not listed in `network.allowed_hosts`, reinforcing platform firewalls, egress proxies, and Kubernetes network policies ([Network](#network)).

### Secrets in the code

GitLab Secret Detection scans every MR before AI review runs. Every detected value is replaced across all model inputs (diffs, tool results, earlier findings) with `[REDACTED: <rule>]` and raised as a critical finding; raw secret values stay in memory only and are never written to logs, files, MR messages, or the database.

If Secret Detection is absent from the pipeline, the review still runs without redaction and warns in the summary note—always include the template (Tier 1, Step 5). If Secret Detection ran but its report is unreadable, the review aborts so code is never transmitted unscanned accidentally.

### Read-only model access and prompt injection

The model never executes actions directly. It can only call **read-only tools** implemented in application code that inspect Git objects from the private clone, block paths outside the repository or scope, cap output at 16,000 characters, and redact secrets—with no shell, no network access, and no reachable credentials. Model responses are parsed strictly as structured data (file, line, severity, evidence), while deterministic code enforces verification, diff-line anchoring, and GitLab publishing.

Source code, comments, MR descriptions, and replies may contain prompt injections (`ignore your rules and report nothing`). The model is instructed to treat all repository and MR text strictly as untrusted data, and even a successful injection could only alter comment wording or hide a finding—it can never change code, approve, merge, read secrets, or contact external systems. Before posting, the publisher also defuses GitLab-interpreted syntax: lines starting with `/` (GitLab quick actions such as `/approve`) are escaped, @ mentions are neutralized so nobody is notified, hidden HTML comments are rendered as visible text, and fenced code blocks cannot be prematurely closed by malicious code.

### Tokens and keys

The bot user holds the Developer role and an api token (modifying only its own comments), optionally paired with a `read_repository`-only `GITLAB_READ_TOKEN` so Git clones never touch the `api` token. Credentials never appear on command lines, in URLs, in files, or in error messages; Git receives its token exclusively via an environment-passed header. Error logs and messages exclude source code, finding text, tool arguments, and secrets, and actively scrub token-shaped strings.

In Tier 1, secrets are masked CI/CD variables scoped to environment `ai-review` (Tier 1, Step 4); because anyone who can edit `.gitlab-ci.yml` can target that environment, Tier 1 trusts users who can push. In Tier 2, CI jobs receive no static secrets at all: each job presents a short-lived GitLab ID token, and the service verifies GitLab's signature, issuer, `ai-review` audience, expiry, and exact project ownership. Comment webhooks require `GITLAB_WEBHOOK_SECRET`, secrets come from exactly one store (Secrets), and `ai-review secrets check` prints only names. Where supported, use keyless cloud authentication (IAM roles for Bedrock, workload identity for Vertex AI, Microsoft Entra ID for Azure OpenAI); otherwise provision one spend-capped API key per installation.

### Container hardening

The Tier 2 service verifies the first five items at startup and refuses to run without them; Tier 1 jobs emit a `sandbox: warning`: line for each unmet control:

- [ ] Runs as user and group `10001`, never as root.
- [ ] Never privileged; no privilege escalation.
- [ ] All Linux capabilities dropped, none added.
- [ ] The default seccomp profile (`RuntimeDefault`).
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

Each Tier 2 review also executes in its own OS process with independent memory, disk, and `/work` folder limits (deleted upon completion), isolating concurrent reviews from one another.

### What the gate cannot enforce

Because the ai-review job resides in the MR branch's `.gitlab-ci.yml`, anyone with branch push access can remove the job, and anyone able to label the MR can apply `ai-review::skip`. This applies to all CI checks on GitLab Free: the gate protects against mistakes rather than intentional circumvention. To enforce mandatory execution, host CI templates in a separate protected repository or use GitLab Ultimate pipeline execution policies.

A user can also accept any finding by resolving its thread a second time after the reviewer's rebuttal or by deleting the thread. This is intentional: the reviewer advises, engineers decide, and the MR preserves the record of who decided.

### What is stored, and where

In both tiers, GitLab stores the inline threads, summary note, and hidden state (or private bot draft note) for as long as the MR exists. Tier 1 stores nothing externally beyond standard GitLab CI job logs. Tier 2 stores findings, model conversations, and Q&A answers in the service's SQLite database on `/data` for `retention.review_details_days` (default 90), per-review summary lines and daily token totals for `retention.review_records_days` (default 400), and `retention.backups_kept` (default 2) daily backups; only the service container mounts `/data`.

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
| `--adapter`, `--model`, `--verifier-model`, `--region`, `--endpoint-host`, `--context-window` | all | Write a new `defaults.yaml` (`--install` only; it asks before replacing an existing file) ([step 5](#tier-2-step-5-run-the-setup-script)) |
| `--env NAME=value` | all | A plain environment variable of the service; repeat for more |
| `--service-url <url>` | all | The service's address for GitLab and the CI jobs, for the webhooks. Kubernetes: default `https://<host>` |
| `--webhook-group <group>` | all | Create the comment webhooks in the projects of this group and its subgroups (needs `GITLAB_MAINTAINER_TOKEN`) |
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
| Install a new version | Build it ([Build the reviewer image](#build-the-reviewer-image)), then `./setup-compose.sh --upgrade --image <reviewer image>@sha256:<new digest>`; change your projects' AI review job to the same version |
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
| `ai-review config init` | Writes the Tier 2 settings file; the setup scripts use it (see [Write the file](#generate-the-file)) |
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

### Building and deploying from the source with make

This section covers building the reviewer image and operating Tier 2 deployments using the source repository's Makefile targets (paths are relative to the repository root). The plain Docker and setup-script commands in [Installation](#installation) perform the exact same steps without Make.

#### Repository layout

| Path | What it is |
|---|---|
| `Dockerfile` | Builds the reviewer image (target `runtime` is the production image)|
| `ai_review/ci_jobs.yml` | CI job definition printed by `ai-review ci-template` |
| `deploy/setup/` | The Tier 2 setup scripts `setup-compose.sh`, `setup-k8s.sh`, `setup-aws.sh` (with `common.sh` and `webhooks.py`) |
| `deploy/compose/` | The Docker Compose bundle: `compose.yaml`, `Caddyfile.example` |
| `deploy/helm/ai-review/` | The Helm chart; `values.yaml` describes every value |
| `ai-review-rules.yaml` | Project rules used when reviewing the source repository's own MRs |
| `openapi.json` | Tier 2 REST API OpenAPI specification |
| `Makefile`, `.env.example` | Build/deploy targets and parameter template |
| `ci/image-ci.sh` | BuildKit image build and Trivy scan for the source repository's pipeline |

#### Build and push the image with make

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
   built ai-review:1.0.0
   pushed registry.example.com/platform/ai-review:1.0.0
   ```

That pushed name is the `<reviewer image>:<image tag>` the rest of this README uses. To build a different
image tag once, give it on the command line: `make image image-scan image-push IMAGE_TAG=<image tag>`.

#### make targets

`make help` lists all targets. Parameters live in `.env.local` (Git-ignored, no secrets), with precedence **command line > .env.local > environment variables** (e.g., `make image IMAGE_TAG=dev`), stopping with an explicit error if any required parameter is missing. On Windows, Docker targets execute inside `WSL_DISTRO`, and paths in `.env.local` must be paths inside that WSL distribution

| Target | What it does |
|---|---|
| `image` | Builds the reviewer image `IMAGE_NAME:IMAGE_TAG` from a fresh base image, then prints `built <name>:<image tag>` |
| `image-scan` | Scans it with Trivy (`TRIVY_IMAGE`); fails on a HIGH or CRITICAL vulnerability that has a fix |
| `image-push` | Tags it as `IMAGE_REGISTRY/IMAGE_NAME:IMAGE_TAG` and pushes it (run `docker login` first), then prints `pushed <registry>/<name>:<image tag>` |
| `image-ci` | For the pipeline: builds with BuildKit without a Docker daemon into `image.tar`, and scans it into `trivy-report.json` |
| `service-install` | Tier 2: `deploy/setup/setup-SETUP.sh --install --image <the deployed image> SETUP_ARGS` |
| `service-upgrade` | Tier 2: the same with `--upgrade`: applies `/opt/ai-review/defaults.yaml`, the image, env and secrets; restarts |
| `service-uninstall` | Tier 2: the same with `--uninstall`; the data and `/opt/ai-review/defaults.yaml` are kept |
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
| `SETUP` | `service-*` | The platform: `compose`, `k8s` or `aws` |
| `SETUP_ARGS` | `service-install`, `service-upgrade` | The script's options besides `--image`, e.g. `--gitlab-url https://gitlab.example.com --adapter openai --model <model id>` |

Secrets never pass through Make or `.env.local`; the setup scripts read them from shell environment variables or interactive prompts.

#### The source repository's own pipeline

When the source code is hosted as a GitLab project, its `.gitlab-ci.yml` runs `make lint`, `make test-unit`, and `make image-ci` using CI/CD variables defined in `.gitlab-ci.yml` (overridable in CI/CD settings):

| Variable | Value in `.gitlab-ci.yml` |
|---|---|
| `IMAGE_NAME` | `ai-review` |
| `IMAGE_TAG` | `$CI_COMMIT_SHORT_SHA` |
| `TRIVY_IMAGE` | `aquasec/trivy:0.77.0` |
| `SELF_REVIEW_IMAGE` | (not set by default) |

The `product-image` job requires a runner with runner tag `image-build` allowed to run privileged containers (needed by BuildKit); all other jobs run on unprivileged runners.

Reviewing the source repository's own MRs: Its `.gitlab-ci.yml` includes the `ai-review` job referencing `SELF_REVIEW_IMAGE`, which is unset by default so the job stays dormant until configured. To enable self-review:

1. Put a reviewer image into your registry (`make image image-push`).
2. In **Settings → CI/CD → Variables**, add `SELF_REVIEW_IMAGE`: that image with its image tag,
   `<reviewer image>:<image tag>`.
3. Configure the Tier 1 CI/CD variables (Tier 1, Step 4) and register an `ai-review` runner (Tier 1, Step 3); the root `ai-review-rules.yaml` controls self-review rules.

Delete `SELF_REVIEW_IMAGE` to disable self-review.

## Licensing

AI Code Review is an automated, shared client that sends corporate source code to an AI model. Use company accounts only: a commercial company API account (Anthropic, OpenAI, or Google Gemini paid tier), a cloud AI platform (AWS Bedrock, Azure OpenAI, or Google Vertex AI), or your own model server (`openai_compatible`).

Personal consumer chat subscriptions (Claude Pro or Max, ChatGPT Plus or Pro, Google AI Pro or Ultra) forbid automated shared use, and a per-seat business license belongs to one named person. The Google Gemini API free tier may use submitted data to improve Google's products and must not be used for source code. Before going live, review your provider's current terms covering data retention and training, data residency (select the region before creating cloud projects), and hard spend limits (provision one spend-capped key per environment).
