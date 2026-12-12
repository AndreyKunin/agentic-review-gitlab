# ai-review on AWS

The full installation guide is the repository's [README](../../README.md#install-tier-2).

| Option | When | How |
|---|---|---|
| **EKS** (recommended) | An EKS cluster exists | The Helm chart (`deploy/helm/ai-review`) plus the items below |
| **EC2 + Docker Compose** | No Kubernetes | The Compose bundle (`deploy/compose`) on one instance plus the items below |
| ECS / Fargate | — | **Not supported:** Fargate's persistent storage is EFS, a network file system, and the service keeps SQLite on block storage |

## Both

| Item | Setting |
|---|---|
| **Bedrock without keys** | An IAM role — for the pod (IRSA or EKS Pod Identity) or the instance profile — allowing only `bedrock:InvokeModel` and `bedrock:InvokeModelWithResponseStream` on the model ARNs your `defaults.yaml` names |
| **Secrets** | AWS Secrets Manager, read by the service itself with its IAM role (`secrets.provider: aws` in `defaults.yaml`; the chart then needs no Kubernetes Secret), or through External Secrets (EKS), or written by a start-up script into the Compose bundle's `service.env` with mode `0400` (EC2) — never in user data or plain-text task definitions |
| **Storage** | EBS `gp3`, encrypted — the EBS CSI driver (EKS) or a volume attached to the instance (EC2) |
| **Instance metadata** | IMDSv2 only. EKS nodes: hop limit 1, so pods cannot reach the node's role. EC2 with Compose using the instance's role: hop limit 2, because the container is one network hop further than the instance |
| **Network** | Private subnets; outbound through NAT, ideally an egress proxy or AWS Network Firewall with a host-name allow-list (GitLab, the Bedrock or model endpoints); inbound HTTPS only from the load balancer |
| **Ingress** | An ALB with an ACM certificate, limited to GitLab's and the administrators' source addresses where possible |

## EKS

- Namespace with `pod-security.kubernetes.io/enforce=restricted`, then the chart as its README says.
- `persistence.storageClass`: an encrypted `gp3` class of the EBS CSI driver.
- `serviceAccount.annotations: { eks.amazonaws.com/role-arn: arn:aws:iam::<account>:role/ai-review }` for IRSA
  (or a Pod Identity association for the service account).
- `networkPolicy`: needs a policy engine (the VPC CNI's network policy feature, or Calico). Give the VPC CIDRs of
  GitLab and the egress proxy; Bedrock's public endpoints change addresses, so reach them through the proxy or
  through a VPC interface endpoint (`bedrock-runtime`), whose addresses you can list.
- Ingress: the AWS Load Balancer Controller with `ingress.className: alb` and its annotations.

## EC2

- One instance in a private subnet, an encrypted EBS volume for Docker's data, the instance profile above.
- Admin access through SSM Session Manager; no SSH port.
- Docker Engine with the Compose plugin, then `deploy/compose` as its README says; the reverse proxy behind the
  ALB, or the ALB straight to `127.0.0.1:8080` through a local proxy.
- Backups: EBS snapshots of the Docker volume `ai-review-data` (AWS Backup or Data Lifecycle Manager).
