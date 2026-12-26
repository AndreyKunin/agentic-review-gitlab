# Changelog

Versions follow [semantic versioning](https://semver.org/). The reviewer image uses the version as its image tag
(`1.1.0`), and `ai-review --version` prints it.

## 1.1.0 — 2026-12-25

### Breaking changes

- `setup-compose.sh --install` requires `--service-url`. It asks for it on a terminal; without a terminal it stops
  with exit code 2 (`--service-url is required`). In 1.0.0 the address was needed only for the webhooks. On
  Kubernetes the default stays `https://<host>`.
- A Tier 2 `--install` without `--webhook-group` asks for the group on a terminal. An empty answer, or no
  terminal, means no webhooks, as before.

### New

- **Tier 3**: each developer's own coding agent reviews the MR and publishes through the Review Service, which posts
  the same threads and summary note as Tier 2. There is no pipeline gate and no model key in the service. Install
  it with `--tier 3`, `--oauth-group <group>` and `--agents <agent>,…`. The setup script creates the group's GitLab
  OAuth application (`GITLAB_OWNER_TOKEN`) and removes it on `--uninstall`. The service offers one MCP server at
  `/mcp`.
- `--upgrade --tier 2` and `--upgrade --tier 3` move an installation between the tiers.
- `--verify` checks the installed service at its address. In Tier 3 it also checks where the agents sign in.
- `--agent-pack <agent> --project <folder>` writes an agent pack into a project (Tier 3); `--agent-pack list` lists
  the agents of the installation.
- `ai-review agent-pack list`, `write` and `redirect-uris`; `ai-review config init --gitlab-client-id` writes the
  Tier 3 settings file.
- Make targets `service-verify` and `agent-pack`, and the parameters `TIER`, `AGENT`, `PACK_PROJECT` and
  `PACK_ARGS`.

### Changed

- `--image` takes `<reviewer image>:<image tag>`; the script pulls the image and runs it pinned by its digest. An
  image given by its digest, as in 1.0.0, still works. Docker Compose runs an image that is only on this machine by
  its tag.
- Every action of a setup script ends with `done: …` or `stopped: …`; `--agent-pack list` prints only its list.
- Every review posts the summary note again at the end of the MR and deletes the previous one, so it stays on the
  MR's last page however many threads there are. In 1.0.0 it was edited in place. A previous note that people
  replied under is kept as one line that links to the new note, and its thread is resolved. GitLab announces the new
  note separately from the review's threads: one more notification per review that shows it.
- Whether a GitLab Secret Detection match is test data is judged by the verify model from the code around it, the
  value still hidden, in whatever language the code is written. In 1.0.0 code decided it by words such as `EXAMPLE`
  or `FAKE`, runs and repeats. A match the model gives no verdict for is raised.
- A comment command posted outside the reviewer's own threads is answered in a new comment that links to it, not
  inside the person's discussion.
- The Docker Compose bundle reads the service's memory and CPUs from `/opt/ai-review/.env`, and the service
  believes the TLS proxy's `X-Forwarded-Proto` (Compose: `FORWARDED_ALLOW_IPS`; Helm: `forwardedAllowIps`).

## 1.0.0 — 2026-12-14

The first release. What the reviewer does and how to use it: [README.md](README.md). How to install and configure
it: [INSTALL.md](INSTALL.md). The commands and the API: [REFERENCE.md](REFERENCE.md).
