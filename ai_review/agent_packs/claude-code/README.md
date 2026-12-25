# AI review with Claude Code

This folder holds the `ai-review` skill. With it, Claude Code reviews a GitLab merge request on your machine, with
the AI Review Service of your GitLab. The service gives Claude Code the merge request's threads and the review
instructions; your code stays on your machine.

## Start a review

In Claude Code, in a clone of the project:

```text
/ai-review MR 123
/ai-review MR 123 to a file ~/reviews/payments.md
```

The skill runs only when you type `/ai-review`. By default the review is published to the merge request: the
service posts its threads and summary note as the review bot, and the summary note names you. Before it is
published, Claude Code asks you to allow the call `ai_review_submit`.

The review is written to a file instead when you ask for one, when the merge request is merged or closed, or when
the project's `ai-review-rules.yaml` sets `local_reviews.publish: false`; its full path is shown. By default the
file goes to Claude Code's scratch folder: `%TEMP%\claude\` on Windows, `/tmp/claude-<uid>/` on Linux
and `/private/tmp/claude-<uid>/` on macOS (`CLAUDE_CODE_TMPDIR` moves it). A reboot or a cleanup may clear that
folder, so name a folder of your own to keep the file.

The review runs in its own git worktree next to your clone (`../<repo>.ai-review/mr-<iid>`). Your clone, its files
and its branches are not touched, the merge request's code never runs, and no git hook runs.

## Sign in

The project's `.mcp.json` names the service `ai-review`. The first time, Claude Code asks you to approve it. Then
sign in with GitLab:

- run `/mcp` in Claude Code, choose `ai-review`, and sign in in the browser that opens; or
- run `claude mcp login ai-review` in a terminal.

Claude Code keeps the token; nobody types or pastes one. The token can only read your GitLab user, and it expires
after two hours, when Claude Code refreshes it.

## When sign-in fails

- **The port is taken.** GitLab sends you back to Claude Code on port {{callback_port}}. If another program holds
  that port, move to a spare port ({{spare_ports}}) for yourself only, without changing the project's file:

  ```sh
  claude mcp add-json --scope local ai-review '{"type":"http","url":"{{service_url}}","oauth":{"clientId":"{{client_id}}","callbackPort":<spare port>,"scopes":"{{scope}}"}}'
  ```

  Then sign in again. `claude mcp remove --scope local ai-review` goes back to the project's entry. The skill checks
  the port before it signs in and offers this itself.
- **The browser cannot reach GitLab, or GitLab cannot send you back.** Sign in on a machine whose browser reaches
  your GitLab; a remote session needs the port forwarded to your machine.
- **"The token was not issued for the AI Review Service".** Claude Code signed in without the project's client id,
  for example through an entry of your own. Remove that entry and sign in again through the project's `ai-review`.
