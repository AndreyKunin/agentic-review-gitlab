# ai-review Helm chart

The AI review service (Tier 2) on Kubernetes, with Helm 3 or 4. The chart runs exactly one hardened replica
(an upgrade stops the old pod before it starts the new one), keeps the database on a `ReadWriteOnce` volume and
comes with a network policy that blocks all traffic you do not allow.

The full guide is the repository's [README, *On Kubernetes with Helm*](../../../README.md#on-kubernetes-with-helm).

The image carries this chart. Write it into the subfolder `chart` of a new deployment folder, for example
`~/ai-review`, and run every command below in that deployment folder:

```sh
mkdir ~/ai-review && cd ~/ai-review
docker run --rm -v "$PWD:/out" --user "$(id -u):$(id -g)" <reviewer image>:<image tag> \
  ai-review deploy-files helm --output /out/chart
```

## Install

A word in angle brackets is a value you replace: `<reviewer image>:<image tag>` is the reviewer image (the AI
review service) as you pushed it to your registry, for example `registry.example.com/platform/ai-review:1.0.0`.

1. A namespace that refuses privileged containers:

   ```sh
   kubectl create namespace ai-review
   kubectl label namespace ai-review pod-security.kubernetes.io/enforce=restricted
   ```

2. The service's secrets in a Secret (External Secrets, Sealed Secrets or Vault can produce it as well). The
   service can instead read Vault or AWS Secrets Manager itself; then no Secret is needed (see the README):

   ```sh
   kubectl -n ai-review create secret generic ai-review-env \
     --from-literal=GITLAB_API_TOKEN=<bot token> \
     --from-literal=GITLAB_WEBHOOK_SECRET=<random string> \
     --from-literal=AI_REVIEW_MODEL_API_KEY=<model key>
   ```

3. The service's settings file, which chooses the model, written into the deployment folder:

   ```sh
   docker run --rm -v "$PWD:/out" --user "$(id -u):$(id -g)" <reviewer image>:<image tag> \
     ai-review config init --adapter <adapter> --model <model id> --output /out/defaults.yaml
   ```

4. `values.yaml` in the deployment folder (not `chart/values.yaml`) with the required values:

   ```yaml
   gitlabUrl: <your GitLab address>                      # for example https://gitlab.example.com
   admins: [<GitLab username>, …]                         # AI_REVIEW_ADMINS
   existingSecret: ai-review-env
   image: { repository: "<reviewer image>", digest: "sha256:<digest>" }
   ingress: { host: <the service's host name>, tlsSecret: <TLS Secret for that host> }
   networkPolicy:
     egress:
       gitlab: { cidrs: [10.20.0.0/24] }                    # GitLab's addresses
       proxy:  { cidrs: [10.40.0.5/32], ports: [3128] }     # an egress proxy to the model's public API, or:
       models: { cidrs: [10.30.0.0/16] }                    # your own model server's addresses
   ```

5. Install:

   ```sh
   helm install ai-review ./chart -n ai-review -f values.yaml --set-file seedDefaults=defaults.yaml
   ```

   Then follow the printed notes: the projects' webhooks (`ai-review admin webhooks sync`) and the group CI/CD
   variable `AI_REVIEW_SERVICE_URL`.

## Values

Every value is described in [`values.yaml`](values.yaml). The main ones:

| Value | Default | Meaning |
|---|---|---|
| `gitlabUrl` | — (required) | Your GitLab's address |
| `admins` | `[]` | GitLab usernames allowed to change the settings and read reports |
| `existingSecret` | — | With `secrets.provider: environment` in the settings file (the template's): a Secret whose keys become the service's environment variables |
| `secretFiles` | off | With `secrets.provider: kubernetes`: a Secret mounted as files at `secrets.kubernetes.directory` |
| `vault.tokenAudience` | `vault` | With `secrets.provider: vault`: the audience of the service account token the chart mounts at `secrets.vault.token_file`. No Kubernetes Secret is needed; with `aws` neither |
| `seedDefaults` | — (required) | The settings file. Applied at the first start and whenever it changes |
| `image.digest` | — | Pin the scanned image by digest (preferred over the image tag, `image.tag`) |
| `ingress.host`, `ingress.tlsSecret` | — | The service's host name and its TLS certificate |
| `persistence.size` | `2Gi` | The `/data` volume: block storage, not NFS. Kept when the chart is uninstalled |
| `workVolume.sizeLimit` | `6Gi` | The `/work` scratch space: one copy of a repository per running review |
| `resources` | 1.5 CPU and 5 GiB requested, 4 CPU and 6.5 GiB limit | Enough for 5 reviews and 2 questions at the same time |
| `networkPolicy.egress` | everything blocked | The addresses of GitLab, your model server or an egress proxy, and of the secret store (`secretStore`) if the service reads one. DNS is always allowed |
| `networkPolicy.ingressFrom` | the `ingress-nginx` namespace | Who may call the service |
| `serviceAccount.annotations` | — | For keyless cloud models: IRSA (AWS) or Workload Identity (Google) |
| `runtimeClassName` | — | For example `gvisor`, a stronger sandbox where the cluster offers one |

**Upgrade:** `helm upgrade` with the new digest; the old pod stops first, and interrupted reviews continue after
the start. **Back up:** snapshots of the volume.
