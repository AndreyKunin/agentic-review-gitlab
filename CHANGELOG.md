# Changelog

Versions follow [semantic versioning](https://semver.org/). The reviewer image uses the version as its image tag
(`1.0.0`), and `ai-review --version` prints it.

## 1.0.0 — 2026-12-14

The first release. What the reviewer does and how to use it: [README.md](README.md). How to install and configure
it: [INSTALL.md](INSTALL.md). The commands and the API: [REFERENCE.md](REFERENCE.md).

### Known limitations

- Tier 2 runs exactly one replica of the Review Service, with its SQLite database on block storage: ECS and Fargate
  are not supported.
- On GitLab 19.6.2 the pipeline of an MR from a fork ran in the target project when the fork's author was a
  Developer there; the job still treats it as a fork MR (advisory, on request).
