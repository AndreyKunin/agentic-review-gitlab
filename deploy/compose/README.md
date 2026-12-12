# ai-review with Docker Compose

The AI review service (Tier 2) on one machine, without Kubernetes. The full guide is the repository's
[README, *On one machine with Docker Compose*](../../README.md#on-one-machine-with-docker-compose).

A word in angle brackets is a value you replace: `<reviewer image>:<image tag>` is the reviewer image (the AI
review service) as you pushed it to your registry, for example `registry.example.com/platform/ai-review:1.0.0`.

The files of this folder, `deploy/compose` of the reviewer's repository. The image carries them too; write
them into a new folder with
`docker run --rm -v "$PWD:/out" --user "$(id -u):$(id -g)" <reviewer image>:<image tag> ai-review deploy-files compose --output /out`:

| File | What it is |
|---|---|
| `compose.yaml` | The service: hardened container, data volume, scratch volume, health check |
| `service.env.example` | The template of `service.env`: the service's secrets and GitLab settings |
| `Caddyfile.example` | A reverse proxy with TLS in front of the service |

Before the first start, add two files to your copy of this folder:

1. `service.env`: `cp service.env.example service.env`, fill it in, then `chmod 0400 service.env`. Never
   commit it.
2. `defaults.yaml`: the service's settings, which choose the model. Write it with the image:

   ```sh
   docker run --rm -v "$PWD:/out" --user "$(id -u):$(id -g)" <reviewer image>:<image tag> \
     ai-review config init --adapter <adapter> --model <model id> --output /out/defaults.yaml
   ```

Then start it with the scanned image, pinned by digest:

```sh
export AI_REVIEW_IMAGE=<reviewer image>@sha256:<digest>
docker compose up -d
docker compose ps          # "healthy" after the first start
```

Every `docker compose` command in this folder needs `AI_REVIEW_IMAGE`, so keep it exported. The service listens
on `127.0.0.1:8080`; set `AI_REVIEW_HOST_PORT` to use another port. Put a TLS reverse proxy in front of it and
allow outbound traffic only to DNS, GitLab and the model endpoint.

The container runs as user 10001 with a read-only root filesystem, all capabilities dropped and no new
privileges. The service checks this at start and refuses to run without it (`sandbox: …` in its log).

**Upgrade:** export the new `AI_REVIEW_IMAGE`, then `docker compose up -d`; a running review finishes its current
step and continues after the start. **Back up:** snapshots of the `ai-review-data` volume.
