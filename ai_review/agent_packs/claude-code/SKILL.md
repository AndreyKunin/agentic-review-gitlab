---
name: ai-review
description: >-
  AI review of a GitLab merge request with the AI Review Service. Runs only when the developer types /ai-review
  (for example /ai-review MR 123) or asks for a review "using the ai-review skill"; never for a general code review.
disable-model-invocation: true
argument-hint: "MR <iid or URL> [to a file [<path>]]"
---

{{instructions}}

The developer asked for: $ARGUMENTS
