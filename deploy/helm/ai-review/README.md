# ai-review Helm chart

The AI review service (Tier 2) on Kubernetes, with Helm 3 or 4. The chart runs exactly one hardened replica
(an upgrade stops the old pod before it starts the new one), keeps the database on a `ReadWriteOnce` volume and
comes with a network policy that blocks all traffic you do not allow.

`deploy/setup/setup-k8s.sh` (and `setup-aws.sh` on EKS) installs, upgrades and removes it: see the repository's
[INSTALL.md, *Install Tier 2*](../../../INSTALL.md#install-tier-2). The script passes `/opt/ai-review/defaults.yaml`
as `defaults`, writes `/opt/ai-review/values.yaml` from its options, and adds your own values file (`--values`)
on top, for example for the network policy.

## Values

Every value is described in [`values.yaml`](values.yaml). The main ones:

| Value | Default | Meaning |
|---|---|---|
| `gitlabUrl` | — (required) | Your GitLab's address |
| `existingSecret` | — | With `secrets.provider: environment` in the settings file (the template's): a Secret whose keys become the service's environment variables |
| `secretFiles` | off | With `secrets.provider: kubernetes`: a Secret mounted as files at `secrets.kubernetes.directory` |
| `vault.tokenAudience` | `vault` | With `secrets.provider: vault`: the audience of the service account token the chart mounts at `secrets.vault.token_file`. No Kubernetes Secret is needed; with `aws` neither |
| `defaults` | — (required) | The settings file (`--set-file defaults=/opt/ai-review/defaults.yaml`). Read at start; a change rolls the pod |
| `image.digest` | — | Pin the scanned image by digest (preferred over the image tag, `image.tag`) |
| `ingress.host`, `ingress.tlsSecret` | — | The service's host name and its TLS certificate |
| `persistence.size` | `2Gi` | The `/data` volume: block storage, not NFS. Kept when the chart is uninstalled |
| `workVolume.sizeLimit` | `6Gi` | The `/work` scratch space: one copy of a repository per running review |
| `resources` | 1.5 CPU and 5 GiB requested, 4 CPU and 6.5 GiB limit | Enough for 5 reviews and 2 questions at the same time |
| `networkPolicy.egress` | everything blocked | The addresses of GitLab, your model server or an egress proxy, and of the secret store (`secretStore`) if the service reads one. DNS is always allowed |
| `networkPolicy.ingressFrom` | the `ingress-nginx` namespace | Who may call the service |
| `serviceAccount.annotations` | — | For keyless cloud models: IRSA (AWS) or Workload Identity (Google) |
| `runtimeClassName` | — | For example `gvisor`, a stronger sandbox where the cluster offers one |

**Install, upgrade, uninstall:** with `setup-k8s.sh` or `setup-aws.sh`, not with helm by hand: they also keep the
settings file, the secrets and the webhooks in step. **Back up:** snapshots of the volume.
