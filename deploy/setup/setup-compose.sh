#!/bin/sh
## The AI review service (Tier 2 or Tier 3) on one machine with Docker Compose. Run it on that machine.
##
##   ./setup-compose.sh --install   --image REF --gitlab-url URL --adapter NAME --model ID [options]   Tier 2
##   ./setup-compose.sh --install   --tier 3 --image REF --gitlab-url URL --oauth-group GROUP --agents IDS [options]
##   ./setup-compose.sh --upgrade   [--image REF] [--tier N] [options]   apply a changed defaults.yaml, image,
##                                                               env, secrets; with --tier, move to that tier
##   ./setup-compose.sh --uninstall                              stop and remove the service; data and defaults kept
##   ./setup-compose.sh --verify                                 the service answers at its address (Tier 3: and
##                                                               where the agents sign in)
##   ./setup-compose.sh --agent-pack AGENT --project DIR [--approval] [--private-network]
##                                                               Tier 3: write AGENT's pack into the project DIR
##                                                               (--agent-pack list: the agents)
##
## Everything lives in /opt/ai-review: defaults.yaml (the settings: edit it, then --upgrade), compose.yaml,
## .env (image, port), service.env (GitLab address, secrets; mode 0600), setup.env (the options given).
##
## Options (--upgrade keeps what --install was given unless given again):
##   --tier 2 | 3             Tier 2 (default at install) reviews in the service; Tier 3 publishes the developers'
##                            own agents' reviews. Another tier on --upgrade writes a new defaults.yaml (the old
##                            one kept as defaults.yaml.bak) and removes the old tier's secrets and webhooks
##   --image REF              the reviewer image and its image tag, e.g. registry.example.com/platform/ai-review:1.1.0;
##                            it runs pinned by digest (a registry's image is pulled first)
##   --gitlab-url URL         where the service reaches GitLab
##   --adapter, --model, --verifier-model, --region, --endpoint-host, --context-window
##                            Tier 2: write a new defaults.yaml (install, or a move to Tier 2; at install asked
##                            before replacing an existing one)
##   --oauth-group GROUP      Tier 3: the GitLab group that owns the OAuth application the developers sign in
##                            with; the script makes it (and remakes or removes it) with GITLAB_OWNER_TOKEN
##   --agents IDS             Tier 3: the coding agents your developers use, comma-separated, e.g.
##                            claude-code,cursor (asked when not given, with the list)
##   --env NAME=value         a plain variable of the service, e.g. AI_REVIEW_MODEL_BASE_URL=..., repeatable
##   --port N                 the host port (default 8080)
##   --listen ADDRESS         the host address it listens on (default 127.0.0.1: only a local reverse proxy)
##   --service-url URL        the service's address for GitLab, the CI jobs and the agents, e.g. https://ai-review.example.com
##   --webhook-group GROUP    Tier 2: create the /ai-review comment webhooks in GROUP's projects (needs --service-url)
##
## Secrets come from the environment, else they are asked for (--install, or a move to the tier): GITLAB_API_TOKEN;
## Tier 2: AI_REVIEW_MODEL_API_KEY, GITLAB_READ_TOKEN (optional), GITLAB_WEBHOOK_SECRET (generated when not set),
## GITLAB_MAINTAINER_TOKEN (webhooks only, never stored); Tier 3: AI_REVIEW_SIGNING_KEY (generated when not set),
## GITLAB_OWNER_TOKEN (the group's OAuth application only, never stored).
## --upgrade changes a secret only when it is set in the environment.
. "$(dirname "$0")/common.sh"

PORT=8080 LISTEN=127.0.0.1
LOCAL_IMAGES=yes  # the image may be one built on this machine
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
    # Tier 3 reviews nothing in the service: a small share of the machine (Tier 2: compose.yaml's own)
    [ "$TIER" = 2 ] || printf 'AI_REVIEW_MEM_RESERVATION=256m\nAI_REVIEW_MEM_LIMIT=1g\nAI_REVIEW_CPUS=1\n' \
        >>"$CONFIG_DIR/.env"
    merge_lines "$CONFIG_DIR/service.env" "GITLAB_URL=$GITLAB_URL
$SECRETS$ENVS"  # each a line: merge_lines ends the last one
    drop_lines "$CONFIG_DIR/service.env" "$DROPPED"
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

platform_upgrade() {  # a restart in every case: a Tier 2 review that runs resumes at its next start
    files
    compose up -d --force-recreate --wait
    started
}

platform_uninstall() {
    [ ! -f "$CONFIG_DIR/compose.yaml" ] || compose down  # gone: an earlier --uninstall stopped after it
    rm -f "$CONFIG_DIR/compose.yaml" "$CONFIG_DIR/Caddyfile.example" "$CONFIG_DIR/.env" "$CONFIG_DIR/service.env"
    say "the data volumes are kept; to delete them: docker volume rm ai-review_ai-review-data ai-review_ai-review-work"
}

platform_secret() { sed -n "s/^$1=//p" "$CONFIG_DIR/service.env"; }

main "$@"
