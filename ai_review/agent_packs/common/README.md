# AI review with {{title}}

This pack lets {{title}} review a GitLab merge request on your machine, with the AI Review Service of your GitLab.
The service gives {{title}} the merge request's threads and the review instructions; your code stays on your
machine.

## Start a review

In {{title}}, in a clone of the project:

```text
{{start}} MR 123
{{start}} MR 123 to a file ~/reviews/payments.md
```

{{start_note}}

By default the review is published to the merge request: the service posts its threads and summary note as the
review bot, and the summary note names you. Before it is published, {{title}} asks you to allow the call
`ai_review_submit`.

The review is written to a file instead when you ask for one, when the merge request is merged or closed, or when
the project's `ai-review-rules.yaml` sets `local_reviews.publish: false`. The file goes to {{scratch}}, unless you
name a folder of your own; a reboot or a cleanup may clear temporary folders.

The review runs in its own git worktree next to your clone (`../<repo>.ai-review/mr-<iid>`). Your clone, its files
and its branches are not touched, the merge request's code never runs, and no git hook runs.

## Set up and sign in

{{setup}}

Then sign in with GitLab: {{sign_in}}. {{title}} keeps the token; nobody types or pastes one. The token can only
read your GitLab user, and it expires after two hours.

## When sign-in fails

- **The callback port.** {{port_help}}
- **The browser cannot reach GitLab, or GitLab cannot send you back.** Sign in on a machine whose browser reaches
  your GitLab; a remote session needs the callback port forwarded to your machine.
- **"The token was not issued for the AI Review Service".** {{title}} signed in without the pack's client id, for
  example through a server entry of your own. Remove that entry and sign in again through the pack's `ai-review`.
