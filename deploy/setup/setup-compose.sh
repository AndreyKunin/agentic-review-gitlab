#!/bin/sh
## The AI review service (Tier 2) on one machine with Docker Compose. Run it on that machine.
##
##   ./setup-compose.sh --install   --image REF --gitlab-url URL --adapter NAME --model ID [options]
##   ./setup-compose.sh --upgrade   [--image REF] [options]      apply a changed defaults.yaml, image, env, secrets
##   ./setup-compose.sh --uninstall                              stop and remove the service; data and defaults kept
##
## Everything lives in /opt/ai-review: defaults.yaml (the settings: edit it, then --upgrade), compose.yaml,
## .env (image, port), service.env (GitLab address, secrets; mode 0600), setup.env (the options given).
##
## Options (--upgrade keeps what --install was given unless given again):
##   --image REF              the reviewer image, e.g. registry.example.com/platform/ai-review@sha256:...
##   --gitlab-url URL         where the service reaches GitLab
##   --adapter, --model, --verifier-model, --region, --endpoint-host, --context-window
##                            write a new defaults.yaml (install; asked before replacing an existing one)
##   --env NAME=value         a plain variable of the service, e.g. AI_REVIEW_MODEL_BASE_URL=..., repeatable
##   --port N                 the host port (default 8080)
##   --listen ADDRESS         the host address it listens on (default 127.0.0.1: only a local reverse proxy)
##   --service-url URL        the service's address for GitLab and the CI jobs, e.g. https://ai-review.example.com
##   --webhook-group GROUP    create the /ai-review comment webhooks in GROUP's projects (needs --service-url)
##
## Secrets come from the environment, else they are asked for (--install): GITLAB_API_TOKEN, AI_REVIEW_MODEL_API_KEY,
## GITLAB_READ_TOKEN (optional), GITLAB_WEBHOOK_SECRET (generated when not set), GITLAB_MAINTAINER_TOKEN (webhooks
## only, never stored). --upgrade changes a secret only when it is set in the environment.
. "$(dirname "$0")/common.sh"

PORT=8080 LISTEN=127.0.0.1
PLATFORM_SETTINGS="PORT LISTEN"
PLATFORM_COMMANDS=

platform_option() {
    case $1 in
    --port) PORT=$2 ;;
    --listen) LISTEN=$2 ;;
    *) return 1 ;;
    esac
}

platform_defaults() { :; }

compose() { docker compose -p ai-review --project-directory "$CONFIG_DIR" -f "$CONFIG_DIR/compose.yaml" "$@"; }

files() {
    cp "$DEPLOY/compose/compose.yaml" "$DEPLOY/compose/Caddyfile.example" "$CONFIG_DIR/"
    printf 'AI_REVIEW_IMAGE=%s\nAI_REVIEW_HOST_PORT=%s\nAI_REVIEW_LISTEN=%s\n' "$IMAGE" "$PORT" "$LISTEN" \
        >"$CONFIG_DIR/.env"
    merge_lines "$CONFIG_DIR/service.env" "GITLAB_URL=$GITLAB_URL
$SECRETS$ENVS"
}

started() {
    compose exec -T ai-review ai-review secrets check >&2
    say "the service answers on http://$LISTEN:$PORT (logs: cd $CONFIG_DIR && docker compose logs -f)"
}

platform_install() {
    docker compose version >/dev/null 2>&1 || die "the Docker Compose plugin is not installed"
    files
    compose up -d --wait
    started
}

platform_upgrade() {  # a restart in every case: a review that runs resumes at its next start
    files
    compose up -d --force-recreate --wait
    started
}

platform_uninstall() {
    compose down
    rm -f "$CONFIG_DIR/compose.yaml" "$CONFIG_DIR/Caddyfile.example" "$CONFIG_DIR/.env" "$CONFIG_DIR/service.env"
    say "the data volumes are kept; to delete them: docker volume rm ai-review_ai-review-data ai-review_ai-review-work"
}

platform_secret() { sed -n "s/^$1=//p" "$CONFIG_DIR/service.env"; }

main "$@"
