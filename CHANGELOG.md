# Changelog

Versions follow [semantic versioning](https://semver.org/). The version is also the reviewer image's tag.

## 1.1.0 — 2026-12-25

### New

- **Tier 3.** Developers review MRs with their own coding agent, which posts through the Review Service the same
  threads and summary as Tier 2. The service holds no model key and runs no pipeline. Install with `--tier 3`.
- Move an installation between tiers with `--upgrade --tier 2|3`.
- Check an installation with `--verify`.
- Add an agent pack to a project with `--agent-pack <agent> --project <folder>`.

### Changed

- `--image` takes `<reviewer image>:<image tag>`. The script pins the image by its digest.
- The summary note moves to the end of the MR after each review, so it is always easy to find.
- The model decides whether a detected secret is test data. Keyword lists no longer decide it.
- A command posted outside the reviewer's threads gets its answer in a new comment.

### Breaking changes

- Docker Compose `--install` needs `--service-url`.
- A Tier 2 `--install` without `--webhook-group` asks for the group when run in a terminal.

## 1.0.0 — 2026-12-14

The first release. See [README.md](README.md), [INSTALL.md](INSTALL.md) and [REFERENCE.md](REFERENCE.md).
