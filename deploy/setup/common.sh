# Shared by setup-compose.sh, setup-k8s.sh and setup-aws.sh (INSTALL.md "Install Tier 2"); not run by itself.
# Each script defines platform_option, platform_install, platform_upgrade, platform_uninstall and
# platform_secret, then calls main "$@".
set -eu

CONFIG_DIR=/opt/ai-review            # fixed: the golden defaults.yaml and the files the scripts manage
DEFAULTS=$CONFIG_DIR/defaults.yaml   # the installation's settings; never deleted by the scripts
SETTINGS=$CONFIG_DIR/setup.env       # what --install was given, reused by --upgrade and --uninstall; no secrets
DEPLOY=$(cd "$(dirname "$0")/.." && pwd)   # deploy/: setup/, compose/, helm/ai-review/
SECRET_NAMES="GITLAB_API_TOKEN GITLAB_READ_TOKEN GITLAB_WEBHOOK_SECRET AI_REVIEW_MODEL_API_KEY"

ACTION= IMAGE= GITLAB_URL= SERVICE_URL= WEBHOOK_GROUP= ENVS=
ADAPTER= MODEL= VERIFIER_MODEL= REGION= ENDPOINT_HOST= CONTEXT_WINDOW=

say() { printf '%s\n' "$*" >&2; }
die() { say "error: $*"; exit 2; }
need() { for c in "$@"; do command -v "$c" >/dev/null 2>&1 || die "$c is not installed"; done; }
usage() { sed -n 's/^## \{0,1\}//p' "${AI_REVIEW_USAGE:-$0}"; exit "${1:-2}"; }

ask() {  # a yes/no question; no terminal: no
    [ -t 0 ] || return 1
    printf '%s [y/N] ' "$1" >&2
    read -r answer
    case $answer in y | Y | yes) return 0 ;; *) return 1 ;; esac
}

quote() { printf "'%s'" "$(printf %s "$1" | sed "s/'/'\\\\''/g")"; }

# ── options ──────────────────────────────────────────────────────────────────

parse() {
    while [ $# -gt 0 ]; do
        case $1 in
        --install | --upgrade | --uninstall)
            [ -z "$ACTION" ] || die "give one of --install, --upgrade, --uninstall"
            ACTION=${1#--} ;;
        -h | --help) usage 0 ;;
        *)
            [ $# -ge 2 ] && [ -n "$2" ] || die "$1 needs a value (--help lists the options)"
            case $1 in
            --image) IMAGE=$2 ;;
            --gitlab-url) GITLAB_URL=$2 ;;
            --service-url) SERVICE_URL=$2 ;;
            --webhook-group) WEBHOOK_GROUP=$2 ;;
            --env) case $2 in *=*) ENVS="$ENVS$2
" ;; *) die "--env takes NAME=value" ;; esac ;;
            --adapter) ADAPTER=$2 ;;
            --model) MODEL=$2 ;;
            --verifier-model) VERIFIER_MODEL=$2 ;;
            --region) REGION=$2 ;;
            --endpoint-host) ENDPOINT_HOST=$2 ;;
            --context-window) CONTEXT_WINDOW=$2 ;;
            *) platform_option "$1" "$2" || die "unknown option $1 (--help lists the options)" ;;
            esac
            shift ;;
        esac
        shift
    done
    [ -n "$ACTION" ] || usage
}

# what --install was given: read before the options (they win), written after a successful install or upgrade
load_settings() { [ ! -f "$SETTINGS" ] || . "$SETTINGS"; }
save_settings() {
    : >"$SETTINGS"
    for name in IMAGE GITLAB_URL SERVICE_URL WEBHOOK_GROUP ENVS $PLATFORM_SETTINGS; do
        eval "value=\${$name-}"
        printf '%s=%s\n' "$name" "$(quote "$value")" >>"$SETTINGS"
    done
}

# ── the configuration directory and defaults.yaml ────────────────────────────

config_dir() {
    if [ ! -d "$CONFIG_DIR" ]; then
        say "creating $CONFIG_DIR (sudo)"
        sudo mkdir -p "$CONFIG_DIR"
        sudo chown "$(id -u):$(id -g)" "$CONFIG_DIR"
    fi
    [ -w "$CONFIG_DIR" ] || die "$CONFIG_DIR is not writable for $(id -un)"
    chmod 0700 "$CONFIG_DIR"
}

# install: write defaults.yaml from the image's template, unless it exists and is kept
write_defaults() {
    if [ -f "$DEFAULTS" ] && ! ask "$DEFAULTS exists. Replace it with a new one from the image's template?"; then
        say "keeping $DEFAULTS"
        return 0
    fi
    [ -n "$ADAPTER" ] && [ -n "$MODEL" ] || die "--adapter and --model are needed to write $DEFAULTS"
    set -- --adapter "$ADAPTER" --model "$MODEL"
    [ -z "$VERIFIER_MODEL" ] || set -- "$@" --verifier-model "$VERIFIER_MODEL"
    [ -z "$REGION" ] || set -- "$@" --region "$REGION"
    [ -z "$ENDPOINT_HOST" ] || set -- "$@" --endpoint-host "$ENDPOINT_HOST"
    [ -z "$CONTEXT_WINDOW" ] || set -- "$@" --context-window "$CONTEXT_WINDOW"
    rm -f "$CONFIG_DIR/defaults.yaml.new"
    docker run --rm --user "$(id -u):$(id -g)" -v "$CONFIG_DIR:/out" "$IMAGE" \
        ai-review config init "$@" --output /out/defaults.yaml.new >&2
    platform_defaults "$CONFIG_DIR/defaults.yaml.new"
    mv "$CONFIG_DIR/defaults.yaml.new" "$DEFAULTS"
    say "wrote $DEFAULTS: change it there, then run --upgrade"
}

check_defaults() {
    [ -f "$DEFAULTS" ] || die "$DEFAULTS is missing: run --install first"
    docker run --rm -v "$DEFAULTS:/defaults.yaml:ro" "$IMAGE" ai-review config validate /defaults.yaml >&2 ||
        die "$DEFAULTS is not valid (above)"
}

# ── secrets: from the environment, else typed (install only), never on the command line ──

# install: every secret, typed when not in the environment; upgrade: only those in the environment
collect_secrets() {
    if [ "$ACTION" = install ]; then
        [ -n "${GITLAB_API_TOKEN-}" ] || GITLAB_API_TOKEN=$(typed "GitLab token of the bot user (scope api)")
        [ -n "$GITLAB_API_TOKEN" ] || die "GITLAB_API_TOKEN is required"
        [ -n "${AI_REVIEW_MODEL_API_KEY-}" ] ||
            AI_REVIEW_MODEL_API_KEY=$(typed "Model provider's API key (empty: Bedrock, Vertex AI, Entra ID)")
        [ -n "${GITLAB_WEBHOOK_SECRET-}" ] ||
            GITLAB_WEBHOOK_SECRET=$(od -An -tx1 -N32 /dev/urandom | tr -d ' \n')
    fi
    SECRETS=
    for name in $SECRET_NAMES; do
        eval "value=\${$name-}"
        [ -z "$value" ] || SECRETS="$SECRETS$name=$value
"
    done
}

asked() {  # a visible answer; no terminal: empty
    [ -t 0 ] || { printf ''; return 0; }
    printf '%s: ' "$1" >&2
    read -r value
    printf '%s' "$value"
}

typed() {
    [ -t 0 ] || { printf ''; return 0; }
    printf '%s: ' "$1" >&2
    stty -echo
    read -r value
    stty echo
    printf '\n' >&2
    printf '%s' "$value"
}

# NAME=value lines of $2 replace or add those of the file $1 (mode 0600, also while it is written)
merge_lines() {
    target=$1
    (
        umask 077
        [ -f "$target" ] || : >"$target"
        printf '%s' "$2" | while IFS= read -r line; do
            [ -n "$line" ] || continue
            grep -v "^${line%%=*}=" "$target" >"$target.tmp" || true
            printf '%s\n' "$line" >>"$target.tmp"
            mv "$target.tmp" "$target"
        done
    )
    chmod 0600 "$target"
}

# ── webhooks for /ai-review comments (with a maintainer's own token, never stored) ──

webhooks() {  # add | remove
    [ -n "$WEBHOOK_GROUP" ] || { say "webhooks: no --webhook-group, none changed"; return 0; }
    [ -n "$SERVICE_URL" ] || die "--service-url is needed for the webhooks"
    [ -n "${GITLAB_MAINTAINER_TOKEN-}" ] ||
        GITLAB_MAINTAINER_TOKEN=$(typed "Your own GitLab token, Maintainer of the projects in $WEBHOOK_GROUP (scope api)")
    [ -n "$GITLAB_MAINTAINER_TOKEN" ] || die "GITLAB_MAINTAINER_TOKEN is required for the webhooks"
    hook_secret=
    [ "$1" = remove ] || hook_secret=$(platform_secret GITLAB_WEBHOOK_SECRET)
    GITLAB_MAINTAINER_TOKEN=$GITLAB_MAINTAINER_TOKEN HOOK_SECRET=$hook_secret \
        docker run --rm -i --network host -e GITLAB_MAINTAINER_TOKEN -e HOOK_SECRET \
        -e GITLAB_URL="$GITLAB_URL" -e GROUP="$WEBHOOK_GROUP" -e HOOK_URL="${SERVICE_URL%/}/v1/gitlab-events" \
        "$IMAGE" python - "$1" <"$DEPLOY/setup/webhooks.py" >&2
}

# ── main ─────────────────────────────────────────────────────────────────────

main() {
    load_settings
    parse "$@"
    need docker $PLATFORM_COMMANDS
    case $ACTION in
    install)
        [ -n "$IMAGE" ] && [ -n "$GITLAB_URL" ] || die "--install needs --image and --gitlab-url"
        [ -n "$SERVICE_URL" ] || [ -n "${HOST-}" ] ||  # Kubernetes: https://HOST
            SERVICE_URL=$(asked "The service's address for GitLab and the CI jobs, e.g. https://ai-review.example.com")
        [ -n "$SERVICE_URL" ] || [ -n "${HOST-}" ] || die "--service-url is required"
        [ -n "$WEBHOOK_GROUP" ] ||
            WEBHOOK_GROUP=$(asked "GitLab group whose projects get the /ai-review comment webhooks (empty: none)")
        config_dir
        write_defaults
        check_defaults
        collect_secrets
        platform_install
        save_settings
        webhooks add ;;
    upgrade)
        [ -f "$SETTINGS" ] || die "$SETTINGS is missing: run --install first"
        check_defaults
        collect_secrets
        platform_upgrade
        save_settings
        webhooks add ;;
    uninstall)
        [ -f "$SETTINGS" ] || die "$SETTINGS is missing: nothing to uninstall"
        webhooks remove
        platform_uninstall
        rm -f "$SETTINGS"
        say "uninstalled; $DEFAULTS is kept" ;;
    esac
}
