# ai-review Helm chart

The AI review service (Tier 2) on Kubernetes: **one** hardened replica (`Recreate`, never two copies on the
same SQLite file), its database on a `ReadWriteOnce` volume, scratch space in `emptyDir`, a default-deny
NetworkPolicy. Works with Helm 3 and Helm 4.

The full guide — secrets, settings, webhooks, sizing, verification — is the repository's
[README, *Tier 2 on Kubernetes (Helm)*](../../../README.md#tier-2-on-kubernetes-helm). This page is the short
version.

## Install

1. A namespace that refuses anything privileged:

   ```sh
   kubectl create namespace ai-review
   kubectl label namespace ai-review pod-security.kubernetes.io/enforce=restricted
   ```

2. The service's secrets in a Secret (or produced by External Secrets, Sealed Secrets or Vault):

   ```sh
   kubectl -n ai-review create secret generic ai-review-env \
     --from-literal=GITLAB_API_TOKEN=… --from-literal=GITLAB_WEBHOOK_SECRET=… \
     --from-literal=ANTHROPIC_API_KEY=…            # the key your defaults.yaml names
   ```

3. A values file — the four required settings:

   ```yaml
   gitlabUrl: https://gitlab.example.com
   existingSecret: ai-review-env
   image: { repository: registry.example.com/platform/ai-review, digest: sha256:… }   # the scanned image
   ingress: { host: ai-review.example.com, tlsSecret: ai-review-tls }
   networkPolicy:
     egress:
       gitlab: { cidrs: [10.20.0.0/24] }         # GitLab's addresses
       models: { cidrs: [10.30.0.0/16] }         # a self-hosted model (vLLM), or:
       proxy:  { cidrs: [10.40.0.5/32], ports: [3128] }   # the egress proxy to public model APIs
   ```

4. `helm install ai-review deploy/helm/ai-review -n ai-review -f values.yaml`, then follow the printed notes:
   the projects' webhooks (`ai-review admin webhooks sync`), the group CI/CD variable `AI_REVIEW_SERVICE_URL`.

## Settings

| Value | Default | Meaning |
|---|---|---|
| `image.digest` | — | Pin the image by digest (preferred over `image.tag`) |
| `existingSecret` / `secretFiles` | — | Secrets as environment variables, or a Secret mounted as files (`secrets.provider: kubernetes` in the seed) |
| `seedDefaults` | built-in | `defaults.yaml` for the **first** start; later changes go through `ai-review admin configuration set` |
| `admins` | `[]` | GitLab usernames allowed to use the admin API |
| `persistence.size` / `storageClass` / `existingClaim` | `2Gi` | `/data` — block storage, not NFS; kept when the chart is uninstalled |
| `workVolume.sizeLimit` | `6Gi` | `/work`, one workspace per running review |
| `resources` | 1.5 CPU / 5 Gi requested, 4 CPU / 6.5 Gi limit | Sized for 5 reviews and 2 questions at once |
| `networkPolicy.egress.*` | deny | GitLab, model, proxy CIDRs; DNS is always allowed. `enabled: false` only if the platform enforces egress |
| `networkPolicy.ingressFrom` | `ingress-nginx` namespace | Who may call the service |
| `serviceAccount.annotations` | — | IRSA / Workload Identity for keyless cloud models |
| `runtimeClassName` | — | e.g. `gvisor`, a stronger sandbox where offered |

**Upgrade:** `helm upgrade` with the new digest — the old pod stops first; interrupted reviews resume.
**Backup:** snapshots of the volume (its storage class).
