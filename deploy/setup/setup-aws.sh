#!/bin/sh
## The AI review service (Tier 2 or Tier 3) on an existing Amazon EKS cluster, with Helm: setup-k8s.sh with AWS's
## parts.
## Run it where kubectl, helm and the aws CLI reach the cluster and the account.
##
##   ./setup-aws.sh --install   --image REF --gitlab-url URL --host NAME --aws-region REGION --adapter NAME --model ID [options]
##   ./setup-aws.sh --install   --tier 3 ... --oauth-group GROUP --agents IDS (instead of --adapter, --model)
##   ./setup-aws.sh --upgrade   [--image REF] [--tier N] [options]   apply a changed defaults.yaml, image, env,
##                                                       secrets; with --tier, move to that tier
##   ./setup-aws.sh --uninstall                            remove the release and the secret (7-day recovery);
##                                                         the volume and defaults.yaml are kept
##   ./setup-aws.sh --verify                               the service answers at its address (Tier 3: and
##                                                         where the agents sign in)
##   ./setup-aws.sh --agent-pack AGENT --project DIR [--approval] [--private-network]
##                                                         Tier 3: write AGENT's pack into the project DIR
##                                                         (--agent-pack list: the agents)
##
## As setup-k8s.sh (its options apply), except: the secrets go to AWS Secrets Manager, and the service reads them
## itself (defaults.yaml: secrets.provider aws, written by --install); the ingress class is alb and the
## storage class gp3 unless given.
##   --aws-region REGION      the region of the secret (required)
##   --secret-id NAME         the secret's name (default ai-review/production)
##   --role-arn ARN           the pod's IAM role (IRSA): secretsmanager:GetSecretValue on the secret, and
##                            bedrock:InvokeModel* for Bedrock without keys (Tier 2)
##   --storage-class NAME     default gp3
## The network policy needs the addresses of Secrets Manager (a VPC endpoint) and GitLab: give them with --values.
AI_REVIEW_PLATFORM=aws AI_REVIEW_USAGE=$0 exec sh "$(dirname "$0")/setup-k8s.sh" "$@"
