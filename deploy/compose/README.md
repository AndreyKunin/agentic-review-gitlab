# ai-review with Docker Compose

The AI review service (Tier 2) on one machine — any VM, on-premises or cloud — without Kubernetes. The full
guide is the repository's [README](../../README.md#tier-2-on-docker-compose).

1. Docker Engine with the Compose plugin. Enable user-namespace remapping or rootless Docker if the host's policy
   asks for it.
2. Copy this directory. Create the secrets file and protect it:

   ```sh
   cp .env.example .env.local && chmod 0400 .env.local     # fill in; never commit it
   ```

3. A TLS reverse proxy in front of `127.0.0.1:8080` — e.g. Caddy with `Caddyfile.example`.
4. Restrict outbound traffic to DNS, GitLab and the model endpoints (host firewall or egress proxy).
5. Start it with the scanned image, pinned by digest:

   ```sh
   AI_REVIEW_IMAGE=registry.example.com/platform/ai-review@sha256:… docker compose up -d
   docker compose ps          # healthy after the first start
   ```

6. In GitLab: the projects' webhooks (`ai-review admin webhooks sync`) and the group CI/CD variable
   `AI_REVIEW_SERVICE_URL=https://<your host>`.

The container runs as user 10001 with a read-only root, all capabilities dropped and no new privileges; the
service checks this at start and refuses to run without it (`sandbox: …` in its log).

**Upgrade:** a new digest, `docker compose up -d`; a running review finishes its step and resumes.
**Backup:** snapshot the `ai-review-data` volume.
