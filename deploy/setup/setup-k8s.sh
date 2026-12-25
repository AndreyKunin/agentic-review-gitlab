#!/bin/sh
## The AI review service (Tier 2 or Tier 3) on Kubernetes with Helm. Run it where kubectl and helm reach the
## cluster.
##
##   ./setup-k8s.sh --install   --image REF --gitlab-url URL --host NAME --adapter NAME --model ID [options]   Tier 2
##   ./setup-k8s.sh --install   --tier 3 --image REF --gitlab-url URL --host NAME --oauth-group GROUP --agents IDS [options]
##   ./setup-k8s.sh --upgrade   [--image REF] [--tier N] [options]   apply a changed defaults.yaml, image, env,
##                                                         secrets; with --tier, move to that tier
##   ./setup-k8s.sh --uninstall                            remove the release; its volume and defaults.yaml kept
##   ./setup-k8s.sh --verify                               the service answers at its address (Tier 3: and
##                                                         where the agents sign in)
##   ./setup-k8s.sh --agent-pack AGENT --project DIR [--approval] [--private-network]
##                                                         Tier 3: write AGENT's pack into the project DIR
##                                                         (--agent-pack list: the agents)
##
## /opt/ai-review on this machine holds defaults.yaml (the settings: edit it, then --upgrade), values.yaml (what
## the options give the chart) and setup.env (the options given). The secrets go into the Secret ai-review-env.
##
## Options (--upgrade keeps what --install was given unless given again):
##   --tier 2 | 3             Tier 2 (default at install) reviews in the service; Tier 3 publishes the developers'
##                            own agents' reviews. Another tier on --upgrade writes a new defaults.yaml (the old
##                            one kept as defaults.yaml.bak) and removes the old tier's secrets and webhooks
##   --image REF              the reviewer image in your registry and its image tag, e.g.
##                            registry.example.com/platform/ai-review:1.1.0; it runs pinned by the registry's digest
##   --gitlab-url URL         where the service reaches GitLab
##   --host NAME              the service's host name for the ingress, e.g. ai-review.example.com
##   --tls-secret NAME        a TLS Secret for that host (or let cert-manager make one)
##   --ingress-class NAME     the ingress class, e.g. nginx
##   --values FILE            your own values file on top, e.g. the network policy's CIDRs (deploy/helm/ai-review/values.yaml)
##   --namespace NAME         default ai-review;  --release NAME  default ai-review
##   --adapter, --model, --verifier-model, --region, --endpoint-host, --context-window
##                            Tier 2: write a new defaults.yaml (install, or a move to Tier 2; at install asked
##                            before replacing an existing one)
##   --oauth-group GROUP      Tier 3: the GitLab group that owns the OAuth application the developers sign in
##                            with; the script makes it (and remakes or removes it) with GITLAB_OWNER_TOKEN
##   --agents IDS             Tier 3: the coding agents your developers use, comma-separated, e.g.
##                            claude-code,cursor (asked when not given, with the list)
##   --env NAME=value         a plain variable of the service, e.g. AI_REVIEW_MODEL_BASE_URL=..., repeatable
##   --service-url URL        the service's address for GitLab and the agents (default https://HOST)
##   --webhook-group GROUP    Tier 2: create the /ai-review comment webhooks in GROUP's projects
##
## Secrets come from the environment, else they are asked for (--install, or a move to the tier): GITLAB_API_TOKEN;
## Tier 2: AI_REVIEW_MODEL_API_KEY, GITLAB_READ_TOKEN (optional), GITLAB_WEBHOOK_SECRET (generated when not set),
## GITLAB_MAINTAINER_TOKEN (webhooks only, never stored); Tier 3: AI_REVIEW_SIGNING_KEY (generated when not set),
## GITLAB_OWNER_TOKEN (the group's OAuth application only, never stored).
## --upgrade changes a secret only when it is set in the environment.
. "$(dirname "$0")/common.sh"

PLATFORM=${AI_REVIEW_PLATFORM:-k8s}  # aws: setup-aws.sh
NAMESPACE=ai-review RELEASE=ai-review HOST= TLS_SECRET= INGRESS_CLASS= VALUES=
AWS_REGION= SECRET_ID=ai-review/production ROLE_ARN= STORAGE_CLASS=
[ "$PLATFORM" != aws ] || { INGRESS_CLASS=alb STORAGE_CLASS=gp3; }
PLATFORM_SETTINGS="NAMESPACE RELEASE HOST TLS_SECRET INGRESS_CLASS VALUES AWS_REGION SECRET_ID ROLE_ARN STORAGE_CLASS"
PLATFORM_COMMANDS="kubectl helm"
[ "$PLATFORM" != aws ] || PLATFORM_COMMANDS="$PLATFORM_COMMANDS aws"

platform_option() {
    case $1 in
    --namespace) NAMESPACE=$2 ;;
    --release) RELEASE=$2 ;;
    --host) HOST=$2 ;;
    --tls-secret) TLS_SECRET=$2 ;;
    --ingress-class) INGRESS_CLASS=$2 ;;
    --values) VALUES=$(cd "$(dirname "$2")" && pwd)/$(basename "$2") ;;
    *) [ "$PLATFORM" = aws ] || return 1
        case $1 in
        --aws-region) AWS_REGION=$2 ;;
        --secret-id) SECRET_ID=$2 ;;
        --role-arn) ROLE_ARN=$2 ;;
        --storage-class) STORAGE_CLASS=$2 ;;
        *) return 1 ;;
        esac ;;
    esac
}

k() { kubectl -n "$NAMESPACE" "$@"; }
work() { [ -n "${WORK-}" ] || { WORK=$(mktemp -d); CLEANUP='rm -rf "$WORK"'; }; }  # removed by finish

# AWS: the service reads its secrets from Secrets Manager itself
platform_defaults() {
    [ "$PLATFORM" = aws ] || return 0
    [ -n "$AWS_REGION" ] || die "--aws-region is needed"
    host=secretsmanager.$AWS_REGION.amazonaws.com  # the service calls it: network.allowed_hosts must list it
    sed -i -e 's/^  provider: environment /  provider: aws /' \
        -e "s|^  # aws: .*|  aws: { region: $AWS_REGION, secret_id: $SECRET_ID }|" \
        -e "s|^  allowed_hosts: \\[\\]\$|  allowed_hosts:\\n    - $host|" -e "/^  allowed_hosts:\$/a\\    - $host" "$1"
}

json() { printf '"%s"' "$(printf %s "$1" | sed 's/\\/\\\\/g; s/"/\\"/g')"; }

values() {
    case $IMAGE in
    *@*) repository=${IMAGE%%@*} tag= digest=${IMAGE#*@} ;;
    *) case ${IMAGE##*/} in
        *:*) repository=${IMAGE%:*} tag=${IMAGE##*:} ;;
        *) repository=$IMAGE tag=latest ;;
        esac
        digest= ;;
    esac
    secret=ai-review-env
    [ "$PLATFORM" != aws ] || secret=
    {
        printf 'image: {repository: %s, tag: %s, digest: %s}\n' "$(json "$repository")" "$(json "$tag")" "$(json "$digest")"
        printf 'gitlabUrl: %s\nexistingSecret: %s\n' "$(json "$GITLAB_URL")" "$(json "$secret")"
        printf 'ingress: {host: %s, className: %s, tlsSecret: %s}\n' "$(json "$HOST")" "$(json "$INGRESS_CLASS")" "$(json "$TLS_SECRET")"
        [ -z "$STORAGE_CLASS" ] || printf 'persistence: {storageClass: %s}\n' "$(json "$STORAGE_CLASS")"
        [ -z "$ROLE_ARN" ] || printf 'serviceAccount: {annotations: {eks.amazonaws.com/role-arn: %s}}\n' "$(json "$ROLE_ARN")"
        # Tier 3 reviews nothing in the service: small requests, a small /work (Tier 2: the chart's own)
        [ "$TIER" = 2 ] || printf '%s\n' 'resources:' \
            '  requests: {cpu: 200m, memory: 256Mi, ephemeral-storage: 256Mi}' \
            '  limits: {cpu: "1", memory: 1Gi, ephemeral-storage: 2Gi}' 'workVolume: {sizeLimit: 1Gi}'

        printf 'extraEnv:\n'
        printf '%s\n' "$ENVS" | while IFS= read -r line; do
            [ -z "$line" ] || printf '  - {name: %s, value: %s}\n' "$(json "${line%%=*}")" "$(json "${line#*=}")"
        done
    } >"$CONFIG_DIR/values.yaml"
}

# the secrets: those of the store, replaced by the ones given (NAME=value lines in a 0600 file, never arguments)
store_secrets() {
    work
    : >"$WORK/secrets.env"
    chmod 0600 "$WORK/secrets.env"
    if [ "$PLATFORM" = aws ]; then
        current=$(aws secretsmanager get-secret-value --region "$AWS_REGION" --secret-id "$SECRET_ID" \
            --query SecretString --output text 2>/dev/null || true)
        [ -z "$current" ] || printf '%s' "$current" | as_lines >"$WORK/secrets.env"
    elif k get secret ai-review-env >/dev/null 2>&1; then
        k get secret ai-review-env -o go-template='{{range $k, $v := .data}}{{$k}}={{$v | base64decode}}{{"\n"}}{{end}}' \
            >"$WORK/secrets.env"
    fi
    merge_lines "$WORK/secrets.env" "$SECRETS"
    drop_lines "$WORK/secrets.env" "$DROPPED"
    if [ "$PLATFORM" = aws ]; then
        as_json <"$WORK/secrets.env" >"$WORK/secrets.json"
        if [ -n "$current" ]; then
            aws secretsmanager put-secret-value --region "$AWS_REGION" --secret-id "$SECRET_ID" \
                --secret-string "file://$WORK/secrets.json" >/dev/null
        else
            aws secretsmanager create-secret --region "$AWS_REGION" --name "$SECRET_ID" \
                --secret-string "file://$WORK/secrets.json" >/dev/null
        fi
    else
        k create secret generic ai-review-env --from-env-file="$WORK/secrets.env" --dry-run=client -o yaml |
            k apply -f - >/dev/null
    fi
}

# JSON object <-> NAME=value lines, with the image's Python (no jq on the machine needed)
as_lines() { docker run --rm -i "$IMAGE" python -c 'import json,sys; [print(f"{k}={v}") for k, v in json.load(sys.stdin).items()]'; }
as_json() { docker run --rm -i "$IMAGE" python -c 'import json,sys; print(json.dumps(dict(l.rstrip("\n").split("=", 1) for l in sys.stdin if "=" in l)))'; }

deploy() {
    values
    set -- -f "$CONFIG_DIR/values.yaml"
    [ -z "$VALUES" ] || set -- "$@" -f "$VALUES"
    helm upgrade --install "$RELEASE" "$DEPLOY/helm/ai-review" -n "$NAMESPACE" "$@" \
        --set-file defaults="$DEFAULTS" --wait --timeout 10m >&2
}

started() {
    k rollout status "deployment/$RELEASE" --timeout 10m >&2
    k exec "deploy/$RELEASE" -- ai-review secrets check >&2
    say "installed in namespace $NAMESPACE; https://$HOST/readyz answers once the ingress has its address"
}

platform_install() {
    [ -n "$HOST" ] || die "--install needs --host"
    [ -n "$SERVICE_URL" ] || SERVICE_URL=https://$HOST
    kubectl create namespace "$NAMESPACE" --dry-run=client -o yaml | kubectl apply -f - >/dev/null
    kubectl label --overwrite namespace "$NAMESPACE" pod-security.kubernetes.io/enforce=restricted >/dev/null
    store_secrets
    deploy
    started
}

platform_upgrade() {  # a restart in every case: a Tier 2 review that runs resumes at its next start
    [ -z "$SECRETS$DROPPED" ] || store_secrets
    deploy
    k rollout restart "deployment/$RELEASE" >&2
    started
}

platform_uninstall() {
    helm uninstall "$RELEASE" -n "$NAMESPACE" >&2 || true
    if [ "$PLATFORM" = aws ]; then
        aws secretsmanager delete-secret --region "$AWS_REGION" --secret-id "$SECRET_ID" \
            --recovery-window-in-days 7 >/dev/null || true
    else
        k delete secret ai-review-env --ignore-not-found >&2
    fi
    rm -f "$CONFIG_DIR/values.yaml"
    say "the volume is kept; to delete it: kubectl -n $NAMESPACE delete pvc $RELEASE"
}

platform_secret() {
    if [ "$PLATFORM" = aws ]; then
        aws secretsmanager get-secret-value --region "$AWS_REGION" --secret-id "$SECRET_ID" \
            --query SecretString --output text | as_lines | sed -n "s/^$1=//p"
    else
        k get secret ai-review-env -o go-template="{{index .data \"$1\" | base64decode}}"
    fi
}

main "$@"
