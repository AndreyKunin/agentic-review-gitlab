# Shared by setup-compose.sh, setup-k8s.sh and setup-aws.sh (INSTALL.md "Install Tier 2", "Install Tier 3");
# not run by itself. Each script defines platform_option, platform_install, platform_upgrade, platform_uninstall
# and platform_secret, then calls main "$@".
#
# The tier is the one given (--tier 2 or 3), else the one installed, else 2 (user decision 2026-12-24). An
# upgrade to the other tier writes a new defaults.yaml from the image's template (the old one is kept as
# defaults.yaml.bak), and removes what only the old tier used: its secrets, and Tier 2's comment webhooks.
# GitLab's CI/CD variables are never touched.
set -eu

CONFIG_DIR=/opt/ai-review            # fixed: the golden defaults.yaml and the files the scripts manage
DEFAULTS=$CONFIG_DIR/defaults.yaml   # the installation's settings; never deleted by the scripts
SETTINGS=$CONFIG_DIR/setup.env       # what --install was given, reused by --upgrade and --uninstall; no secrets
DEPLOY=$(cd "$(dirname "$0")/.." && pwd)   # deploy/: setup/, compose/, helm/ai-review/
TIER2_SECRETS="GITLAB_READ_TOKEN GITLAB_WEBHOOK_SECRET AI_REVIEW_MODEL_API_KEY"   # besides GITLAB_API_TOKEN
TIER3_SECRETS="AI_REVIEW_SIGNING_KEY"

ACTION= IMAGE= GITLAB_URL= SERVICE_URL= WEBHOOK_GROUP= ENVS= TIER= CURRENT= CHANGED= GROUP_GIVEN=
ADAPTER= MODEL= VERIFIER_MODEL= REGION= ENDPOINT_HOST= CONTEXT_WINDOW= CLIENT_ID=
OAUTH_GROUP= AGENTS= OAUTH_APP= CALLBACKS=  # Tier 3: the group's OAuth application, for these agents
OAUTH_APP_GROUP=  # the group OAUTH_APP is in: OAUTH_GROUP once the application is moved there
# the applications replaced, "<id>:<group> …": deleted once an action finished (kept in setup.env until then)
RETIRE_APPS=
MOVE_FROM= RESUMING=  # a move between the tiers that stopped after the restart: the tier it came from (setup.env)
BACK=  # --upgrade to the tier a stopped move came from: a move back from the tier it installed
NEW_APP= NEW_GROUP= OLD_CLIENT_ID= CLIENT_FILE= SAVED_TIER=  # the application made by this run: deleted if it stops early
APPLYING=  # the platform step has begun: the service may already use the new application
AGENT= PROJECT= APPROVAL= PRIVATE_NETWORK=
LOCAL_IMAGES=  # yes: the platform runs an image of this machine that is in no registry (Docker Compose)

say() { printf '%s\n' "$*" >&2; }
die() { say "error: $*"; exit 2; }

# the last line of every action says whether it finished: "done: …", or "stopped: …" after any failure; a
# listing (--agent-pack list) prints only its list
CLEANUP= DONE= LISTING=
finish() {
    status=$?
    if [ "$status" != 0 ] && [ -n "$NEW_APP" ]; then
        if [ -n "$APPLYING" ]; then keep_oauth_app; else rollback_oauth_app; fi
    elif [ "$status" != 0 ] && [ -n "$APPLYING" ] && [ -n "$MOVE_FROM" ]; then
        say "run --upgrade again to finish the move to Tier $TIER, or --upgrade --tier $MOVE_FROM to go back"
    fi
    [ -z "$CLEANUP" ] || eval "$CLEANUP"
    if [ -n "$ACTION" ]; then
        if [ "$status" = 0 ]; then
            [ -n "$LISTING" ] || say "done: $DONE"
        else
            say "stopped: --$ACTION did not finish (the error is above)"
        fi
    fi
    exit "$status"
}
trap finish EXIT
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
        --install | --upgrade | --uninstall | --verify)
            [ -z "$ACTION" ] || die "give one of --install, --upgrade, --uninstall, --verify, --agent-pack"
            ACTION=${1#--} ;;
        --approval) APPROVAL=1 ;;
        --private-network) PRIVATE_NETWORK=1 ;;
        -h | --help) usage 0 ;;
        *)
            [ $# -ge 2 ] && [ -n "$2" ] || die "$1 needs a value (--help lists the options)"
            case $1 in
            --agent-pack)
                [ -z "$ACTION" ] || die "give one of --install, --upgrade, --uninstall, --verify, --agent-pack"
                ACTION=agent-pack AGENT=$2 ;;
            --project) PROJECT=$2 ;;
            --image) IMAGE=$2 ;;
            --gitlab-url) GITLAB_URL=$2 ;;
            --service-url) SERVICE_URL=$2 ;;
            --webhook-group) WEBHOOK_GROUP=$2 GROUP_GIVEN=1 ;;
            --tier) TIER=$2 ;;
            --oauth-group) OAUTH_GROUP=$2 ;;
            --agents) AGENTS=$(printf %s "$2" | tr ',' ' ' | tr -s ' ' | sed 's/^ //; s/ $//') ;;
            --env) case $2 in *=*) add_env "$2" ;; *) die "--env takes NAME=value" ;; esac ;;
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

# --env NAME=value: one line each (setup.env keeps no line break after the last: a command substitution strips
# it), a NAME given again replaces its value
add_env() {
    kept=$(printf '%s\n' "$ENVS" | grep -v "^${1%%=*}=" | grep -v '^$' || true)
    ENVS="${kept:+$kept
}$1"
}

# what --install was given: read before the options (they win), written after a successful install or upgrade
load_settings() {
    [ ! -f "$SETTINGS" ] || . "$SETTINGS"
    OAUTH_APP_GROUP=${OAUTH_APP_GROUP:-$OAUTH_GROUP}  # a setup.env written before it was kept
    if [ -n "${RETIRE_APP-}" ]; then  # a setup.env written when one application at a time was kept
        RETIRE_APPS="${RETIRE_APPS:+$RETIRE_APPS }$RETIRE_APP:${RETIRE_GROUP-}"
    fi
    RETIRE_APP= RETIRE_GROUP=
}
save_settings() {
    : >"$SETTINGS"
    for name in TIER IMAGE GITLAB_URL SERVICE_URL WEBHOOK_GROUP ENVS OAUTH_GROUP AGENTS OAUTH_APP OAUTH_APP_GROUP CALLBACKS RETIRE_APPS MOVE_FROM \
        $PLATFORM_SETTINGS; do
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

# install: write the tier's defaults.yaml from the image's template, unless it exists and is kept;
# a tier change (replace): the old file is kept as defaults.yaml.bak and a new one is written
write_defaults() {
    if [ -f "$DEFAULTS" ]; then
        if [ "${1-}" = replace ]; then
            cp "$DEFAULTS" "$DEFAULTS.bak"
            say "the Tier $CURRENT settings are kept in $DEFAULTS.bak"
        elif ! ask "$DEFAULTS exists. Replace it with a new one from the image's template?"; then
            say "keeping $DEFAULTS"
            [ "$TIER" = 2 ] || oauth_app "$DEFAULTS"  # its callback ports
            return 0
        fi
    fi
    if [ "$TIER" = 3 ]; then
        set -- --gitlab-client-id pending  # the application's, once it is made from the file's callback ports
    else
        [ -n "$ADAPTER" ] && [ -n "$MODEL" ] || die "--adapter and --model are needed to write the Tier 2 $DEFAULTS"
        set -- --adapter "$ADAPTER" --model "$MODEL"
        [ -z "$VERIFIER_MODEL" ] || set -- "$@" --verifier-model "$VERIFIER_MODEL"
        [ -z "$REGION" ] || set -- "$@" --region "$REGION"
        [ -z "$ENDPOINT_HOST" ] || set -- "$@" --endpoint-host "$ENDPOINT_HOST"
        [ -z "$CONTEXT_WINDOW" ] || set -- "$@" --context-window "$CONTEXT_WINDOW"
    fi
    rm -f "$CONFIG_DIR/defaults.yaml.new"
    docker run --rm --user "$(id -u):$(id -g)" -v "$CONFIG_DIR:/out" "$IMAGE" \
        ai-review config init "$@" --output /out/defaults.yaml.new >/dev/null
    platform_defaults "$CONFIG_DIR/defaults.yaml.new"
    [ "$TIER" = 2 ] || oauth_app "$CONFIG_DIR/defaults.yaml.new"
    mv "$CONFIG_DIR/defaults.yaml.new" "$DEFAULTS"
    say "wrote $DEFAULTS: change it there, then run --upgrade"
}

file_tier() {  # 2 or 3 (Tier 3 has local_reviews, design §9.1); none: no such file
    if [ ! -f "$1" ]; then echo none; elif grep -q '^local_reviews:' "$1"; then echo 3; else echo 2; fi
}

# a stopped move, finished or undone: the settings file of the tier it goes to is put in place (the one there,
# else defaults.yaml.bak, which changes places with it), else written anew (the review of these fixes,
# 2026-12-26: going back that stopped after the swap left --upgrade resuming on the other tier's file)
tier_file_in_place() {
    [ "$(file_tier "$DEFAULTS")" != "$TIER" ] || return 0
    if [ "$(file_tier "$DEFAULTS.bak")" = "$TIER" ]; then
        mv "$DEFAULTS" "$DEFAULTS.tmp"
        mv "$DEFAULTS.bak" "$DEFAULTS"
        mv "$DEFAULTS.tmp" "$DEFAULTS.bak"
        say "the Tier $TIER settings are back in $DEFAULTS; the others are kept in $DEFAULTS.bak"
    else
        write_defaults replace
    fi
}

check_defaults() {
    [ -f "$DEFAULTS" ] || die "$DEFAULTS is missing: run --install first"
    docker run --rm -v "$DEFAULTS:/defaults.yaml:ro" "$IMAGE" ai-review config validate /defaults.yaml >&2 ||
        die "$DEFAULTS is not valid (above)"
    written=$(file_tier "$DEFAULTS")
    [ "$written" = "$TIER" ] || die "$DEFAULTS is a Tier $written file, but the tier is $TIER"
}

# ── the image ────────────────────────────────────────────────────────────────

# --image <reviewer image>:<image tag> runs pinned by its registry's SHA-256 digest, so exactly that build runs: an
# image tag pushed again changes nothing until the next --upgrade. An image in a registry is pulled first (a tag
# pushed again is seen); one only on this machine runs by its tag where the platform allows it (Docker Compose).
pin_image() {
    case $IMAGE in *@sha256:*) return 0 ;; esac
    repository=$IMAGE
    case ${IMAGE##*/} in *:*) repository=${IMAGE%:*} ;; esac
    registry=
    case $IMAGE in */*) case ${IMAGE%%/*} in *.* | *:* | localhost) registry=${IMAGE%%/*} ;; esac ;; esac
    if [ -n "$registry" ]; then
        docker pull --quiet "$IMAGE" >/dev/null || die "cannot pull $IMAGE from $registry (docker login $registry?)"
    else
        docker image inspect "$IMAGE" >/dev/null 2>&1 || die "$IMAGE is not on this machine: build it, or give its name in your registry"
    fi
    for pinned in $(docker image inspect --format '{{range .RepoDigests}}{{println .}}{{end}}' "$IMAGE"); do
        case $pinned in "$repository"@sha256:*) IMAGE=$pinned; say "the image: $IMAGE"; return 0 ;; esac
    done
    [ "$LOCAL_IMAGES" = yes ] || die "$IMAGE is in no registry: push it to your registry and give its name there"
    say "the image: $IMAGE, only on this machine (in no registry)"
}

# ── Tier 3: the GitLab OAuth application, the agent packs ─────────────────────

service_url() { printf '%s' "${SERVICE_URL:-https://${HOST-}}"; }  # Kubernetes: https://HOST by default

image() {  # the reviewer image's own commands; plain HTTP only where --env allowed it (tests)
    if plain_http; then docker run --rm -e AI_REVIEW_ALLOW_PLAIN_HTTP=1 "$@"; else docker run --rm "$@"; fi
}

plain_http() { case $ENVS in *AI_REVIEW_ALLOW_PLAIN_HTTP=1*) return 0 ;; *) return 1 ;; esac; }

# Tier 3 accepts only HTTPS: an http:// address is stopped before anything changes, unless plain HTTP is allowed (tests)
https_only() {
    [ "$TIER" = 3 ] || return 0
    case $(service_url) in https://*) return 0 ;; esac
    plain_http || die "Tier 3 accepts only HTTPS, but the service's address is $(service_url):" \
        "give --service-url https://<the service's host name> (your TLS proxy), or, for a test installation only," \
        "--env AI_REVIEW_ALLOW_PLAIN_HTTP=1"
}

# the coding agents the installation serves: --agents, else asked, from the agents with a pack
agent_rows() { image "$IMAGE" ai-review agent-pack list | awk -F '\t' '$3 == "supported" { print $1 "\t" $2 }'; }
choose_agents() {
    rows=$(agent_rows)
    if [ -z "$AGENTS" ] && [ -t 0 ]; then
        say "The coding agents your developers use (--agents, comma-separated):"
        printf '%s\n' "$rows" | awk -F '\t' '{ printf "  %-16s %s\n", $1, $2 }' >&2
        AGENTS=$(asked "Agents" | tr ',' ' ' | tr -s ' ' | sed 's/^ //; s/ $//')
    fi
    [ -n "$AGENTS" ] || die "--agents is required in Tier 3: $(printf '%s\n' "$rows" | cut -f1 | paste -sd, -)"
    for agent in $AGENTS; do
        printf '%s\n' "$rows" | cut -f1 | grep -qx "$agent" ||
            die "$agent is not an agent the setup script knows: $(printf '%s\n' "$rows" | cut -f1 | paste -sd, -)"
    done
}
agent_titles() {
    rows=$(agent_rows) titles=
    for agent in $AGENTS; do
        titles="${titles:+$titles, }$(printf '%s\n' "$rows" | awk -F '\t' -v id="$agent" '$1 == id { print $2 }')"
    done
    printf '%s' "$titles"
}

choose_oauth_group() {
    [ -n "$OAUTH_GROUP" ] || [ ! -t 0 ] ||
        OAUTH_GROUP=$(asked "GitLab group that owns the OAuth application your developers sign in with (--oauth-group)")
    [ -n "$OAUTH_GROUP" ] || die "--oauth-group is required in Tier 3: the GitLab group that owns the OAuth application"
}

app_groups() {  # the groups of the OAuth applications: the one to make, the one in use, those to remove
    printf '%s\n' $OAUTH_GROUP $OAUTH_APP_GROUP $(for e in $RETIRE_APPS; do printf '%s\n' "${e#*:}"; done) |
        sort -u | tr '\n' ' ' | sed 's/ $//'
}

owner_token() {
    [ -n "${GITLAB_OWNER_TOKEN-}" ] ||
        GITLAB_OWNER_TOKEN=$(typed "Your own GitLab token, Owner of the group $(app_groups) (scope api)")
    [ -n "$GITLAB_OWNER_TOKEN" ] || die "GITLAB_OWNER_TOKEN is required for the group's OAuth application"
}

oauth_helper() {  # create <group> <name> <redirects> | delete <group> <app id>, in the image, with the owner's token
    GITLAB_OWNER_TOKEN=$GITLAB_OWNER_TOKEN docker run --rm -i --network host -e GITLAB_OWNER_TOKEN \
        -e GITLAB_URL="$GITLAB_URL" -e GROUP="$2" -e NAME="${3-}" -e REDIRECTS="${4-}" -e APP_ID="${3-}" \
        "$IMAGE" python - "$1" <"$DEPLOY/setup/oauth_app.py"
}

# The group's OAuth application lists the callback addresses of the agents and of the settings file $1's
# callback ports. Made when there is none, made anew when they or the group changed (GitLab cannot change
# them), and the file is given its Application ID; nothing happens while they are the same. A new one is made
# before the old one goes: the old one is deleted once the action finished (retire_oauth_app), and a run that
# fails deletes the new one and gives the file the old Application ID again (rollback_oauth_app; the review of
# the Tier 3 MR, 2026-12-25: the old one was deleted first, and a later failure left the service without it).
oauth_app() {
    redirects=$(image -v "$1:/defaults.yaml:ro" "$IMAGE" ai-review agent-pack redirect-uris \
        --defaults /defaults.yaml --service-url "$(service_url)" $(for a in $AGENTS; do printf ' --agent %s' "$a"; done)) ||
        die "the callback addresses of $AGENTS could not be worked out (above)"
    wanted=$(printf '%s' "$redirects" | tr '\n' ' ')
    if [ -n "$OAUTH_APP" ] && [ "$wanted" = "$CALLBACKS" ] && [ "$OAUTH_GROUP" = "$OAUTH_APP_GROUP" ]; then
        CLIENT_ID=$(sed -n 's/^    gitlab_client_id: "\{0,1\}\([^" ]*\).*/\1/p' "$DEFAULTS")  # the file in use
        set_client_id "$1"
        return 0
    fi
    owner_token
    name="AI Review ($(service_url | sed 's|^[a-z]*://||; s|/.*||'))"
    created=$(oauth_helper create "$OAUTH_GROUP" "$name" "$redirects") ||
        die "the GitLab OAuth application was not made (above)"
    OLD_CLIENT_ID=$(sed -n 's/^    gitlab_client_id: "\{0,1\}\([^" ]*\).*/\1/p' "$1") CLIENT_FILE=$1
    NEW_APP=${created%% *} NEW_GROUP=$OAUTH_GROUP
    replaced=$OAUTH_APP
    [ -z "$replaced" ] || RETIRE_APPS="${RETIRE_APPS:+$RETIRE_APPS }$OAUTH_APP:$OAUTH_APP_GROUP"
    OAUTH_APP=$NEW_APP OAUTH_APP_GROUP=$OAUTH_GROUP CLIENT_ID=${created#* } CALLBACKS=$wanted
    set_client_id "$1"
    say "configured the GitLab OAuth application \"$name\" in the group $OAUTH_GROUP, for $(agent_titles)"
    [ -z "$replaced" ] || say "its Application ID is new: write the agent packs of your projects again (--agent-pack)"
}

# the action finished: the applications it replaced go, also those earlier runs that stopped left (setup.env;
# the review of the Tier 3 MR, 2026-12-25: one kept at a time, an earlier one was forgotten). A failure to delete
# one only warns and is tried again next time; without GITLAB_OWNER_TOKEN and a terminal to type it, they wait
# for a later action, which does not stop this one after the restart
retire_oauth_app() {
    NEW_APP=
    [ -n "$RETIRE_APPS" ] || return 0
    [ -n "${GITLAB_OWNER_TOKEN-}" ] ||  # typed if there is a terminal; not typed is no failure (the next review, 2026-12-26)
        GITLAB_OWNER_TOKEN=$(typed "Your own GitLab token, Owner of the group $(app_groups) (scope api; empty: later)")
    if [ -z "$GITLAB_OWNER_TOKEN" ]; then
        say "warning: the previous GitLab OAuth application(s) are not removed yet, as GITLAB_OWNER_TOKEN is not set:" \
            "an upgrade with it removes them"
        return 0
    fi
    left=
    for entry in $RETIRE_APPS; do
        if oauth_helper delete "${entry#*:}" "${entry%%:*}"; then
            say "removed the previous GitLab OAuth application of the group ${entry#*:}"
        else
            say "warning: the previous GitLab OAuth application ${entry%%:*} of the group ${entry#*:} was not removed" \
                "(above): it stays in setup.env and is tried again next time"
            left="${left:+$left }$entry"
        fi
    done
    RETIRE_APPS=$left
}

# the action stopped once the platform step had begun: the service may already use the new application, so it
# stays and setup.env records it, with the old ones still to remove (the review of the Tier 3 MR, 2026-12-25: a
# late failure deleted the application the restarted service used); a move between the tiers records where it
# came from, so that --upgrade again finishes it
keep_oauth_app() {
    [ -z "$CHANGED" ] || MOVE_FROM=$CURRENT
    save_settings
    NEW_APP=
    if [ -n "$CHANGED" ]; then
        say "the new GitLab OAuth application stays, as the service may already use it: run --upgrade again to" \
            "finish the move to Tier $TIER"
    else
        say "the new GitLab OAuth application stays, as the service may already use it: run --upgrade again to" \
            "finish; it removes the previous one"
    fi
}

# the action failed: the application it made goes, and the settings file has the one in use again
rollback_oauth_app() {
    oauth_helper delete "$NEW_GROUP" "$NEW_APP" ||
        say "warning: the new GitLab OAuth application $NEW_APP of the group $NEW_GROUP was not removed (above)"
    file=$CLIENT_FILE
    [ -f "$file" ] || file=$DEFAULTS  # defaults.yaml.new was moved in place
    if [ -f "$file" ] && [ -n "$OLD_CLIENT_ID" ]; then CLIENT_ID=$OLD_CLIENT_ID; set_client_id "$file"; fi
    NEW_APP=
}

set_client_id() {
    sed -i "s|^    gitlab_client_id:.*|    gitlab_client_id: \"$CLIENT_ID\"   # the Application ID of the group's GitLab OAuth application, written by the setup script|" "$1"
}

# a move to Tier 2, or an uninstall; also those an earlier run left to remove. GITLAB_OWNER_TOKEN is required:
# nothing later would remove them (the review of these fixes, 2026-12-26: an uninstall only warned, then deleted
# setup.env, which alone remembered them). Recorded at once, so a later stop never names a deleted one.
remove_oauth_app() {
    [ -z "$OAUTH_APP$RETIRE_APPS" ] || owner_token
    retire_oauth_app
    [ -n "$OAUTH_APP" ] || return 0
    oauth_helper delete "$OAUTH_APP_GROUP" "$OAUTH_APP" ||
        die "the GitLab OAuth application $OAUTH_APP of the group $OAUTH_APP_GROUP was not removed (above):" \
            "$SETTINGS keeps it; run --$ACTION again once it can be removed"
    say "removed the GitLab OAuth application of the group $OAUTH_APP_GROUP"
    OAUTH_GROUP= AGENTS= OAUTH_APP= OAUTH_APP_GROUP= CALLBACKS=
    save_settings
}

agent_pack() {
    [ "$TIER" = 3 ] || die "agent packs are for Tier 3; this installation is Tier $TIER"
    if [ "$AGENT" = list ]; then  # the values of --agent-pack, and their agents
        rows=$(agent_rows)
        for agent in $AGENTS; do
            printf '%s\n' "$rows" | awk -F '\t' -v id="$agent" '$1 == id { printf "%-16s %s\n", $1, $2 }'
        done
        LISTING=1
        return 0
    fi
    printf ' %s ' "$AGENTS" | grep -q " $AGENT " || die "$AGENT is not an agent of this installation ($AGENTS):" \
        "add it with --upgrade --agents $(printf %s "$AGENTS" | tr ' ' ','),$AGENT"
    [ -n "$PROJECT" ] || die "--agent-pack needs --project, your project's folder"
    [ -d "$PROJECT" ] || die "$PROJECT is not a folder"
    set -- --agent "$AGENT" --output /project --service-url "$(service_url)" --defaults /defaults.yaml
    [ -z "$APPROVAL" ] || set -- "$@" --approval
    [ -z "$PRIVATE_NETWORK" ] || set -- "$@" --private-network
    image --user "$(id -u):$(id -g)" -v "$(cd "$PROJECT" && pwd):/project" -v "$DEFAULTS:/defaults.yaml:ro" \
        "$IMAGE" ai-review agent-pack write "$@"
}

# the service, as GitLab, the CI jobs and the agents reach it: ready, and in Tier 3 where its agents sign in
verify() {
    image -i --network host -e SERVICE_URL="$(service_url)" -e GITLAB_URL="$GITLAB_URL" -e TIER="$TIER" \
        -v "$DEFAULTS:/defaults.yaml:ro" "$IMAGE" python - /defaults.yaml <"$DEPLOY/setup/verify.py" >&2 ||
        die "the service at $(service_url) does not answer as it should (above)"
}

# ── secrets: from the environment, else typed (install only), never on the command line ──

tier_secrets() { if [ "$1" = 3 ]; then printf '%s' "$TIER3_SECRETS"; else printf '%s' "$TIER2_SECRETS"; fi; }
random_secret() { od -An -tx1 -N32 /dev/urandom | tr -d ' \n'; }  # 32 random bytes, 64 hex characters

# install, or a move to the other tier: every secret the tier needs, typed when not in the environment, the
# generated ones made; otherwise only those in the environment. DROPPED: the old tier's, on a move.
collect_secrets() {
    if [ "$ACTION" = install ]; then
        [ -n "${GITLAB_API_TOKEN-}" ] || GITLAB_API_TOKEN=$(typed "GitLab token of the bot user (scope api)")
        [ -n "$GITLAB_API_TOKEN" ] || die "GITLAB_API_TOKEN is required"
    fi
    if [ "$ACTION" = install ] || [ -n "$CHANGED" ]; then
        if [ "$TIER" = 3 ]; then
            # the stored key is kept: a new one would no longer verify the attribution markers in GitLab
            [ -n "${AI_REVIEW_SIGNING_KEY-}" ] ||
                AI_REVIEW_SIGNING_KEY=$(platform_secret AI_REVIEW_SIGNING_KEY 2>/dev/null || true)
            [ -n "$AI_REVIEW_SIGNING_KEY" ] || AI_REVIEW_SIGNING_KEY=$(random_secret)
        else
            [ -n "${AI_REVIEW_MODEL_API_KEY-}" ] ||
                AI_REVIEW_MODEL_API_KEY=$(typed "Model provider's API key (empty: Bedrock, Vertex AI, Entra ID)")
            [ -n "${GITLAB_WEBHOOK_SECRET-}" ] || GITLAB_WEBHOOK_SECRET=$(random_secret)
        fi
    fi
    DROPPED=
    [ -z "$CHANGED" ] || DROPPED=$(tier_secrets "$CURRENT")
    SECRETS=
    for name in GITLAB_API_TOKEN $(tier_secrets "$TIER"); do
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
        printf '%s\n' "$2" | while IFS= read -r line; do
            [ -n "$line" ] || continue
            grep -v "^${line%%=*}=" "$target" >"$target.tmp" || true
            printf '%s\n' "$line" >>"$target.tmp"
            mv "$target.tmp" "$target"
        done
    )
    chmod 0600 "$target"
}

# the NAME= lines of the names $2 are removed from the file $1 (mode 0600, also while it is written)
drop_lines() {
    [ -f "$1" ] || return 0
    (
        umask 077
        for name in $2; do
            grep -v "^$name=" "$1" >"$1.tmp" || true
            mv "$1.tmp" "$1"
        done
    )
    chmod 0600 "$1"
}

# ── webhooks for /ai-review comments (with a maintainer's own token, never stored) ──

maintainer_token() {
    [ -n "${GITLAB_MAINTAINER_TOKEN-}" ] ||
        GITLAB_MAINTAINER_TOKEN=$(typed "Your own GitLab token, Maintainer of the projects in $WEBHOOK_GROUP (scope api)")
    [ -n "$GITLAB_MAINTAINER_TOKEN" ] || die "GITLAB_MAINTAINER_TOKEN is required for the webhooks"
}

webhooks() {  # add | remove
    [ -n "$WEBHOOK_GROUP" ] || { say "webhooks: no --webhook-group, none changed"; return 0; }
    [ -n "$SERVICE_URL" ] || die "--service-url is needed for the webhooks"
    maintainer_token
    hook_secret=
    [ "$1" = remove ] || hook_secret=$(platform_secret GITLAB_WEBHOOK_SECRET)
    GITLAB_MAINTAINER_TOKEN=$GITLAB_MAINTAINER_TOKEN HOOK_SECRET=$hook_secret \
        docker run --rm -i --network host -e GITLAB_MAINTAINER_TOKEN -e HOOK_SECRET \
        -e GITLAB_URL="$GITLAB_URL" -e GROUP="$WEBHOOK_GROUP" -e HOOK_URL="${SERVICE_URL%/}/v1/gitlab-events" \
        "$IMAGE" python - "$1" <"$DEPLOY/setup/webhooks.py" >&2
}

# ── main ─────────────────────────────────────────────────────────────────────

# the tier: given, else installed (setup.env; one written before tiers were chosen is Tier 2), else 2
choose_tier() {
    if [ -f "$SETTINGS" ]; then CURRENT=${CURRENT:-2}; fi
    [ -n "$TIER" ] || TIER=${CURRENT:-2}
    case $TIER in 2 | 3) ;; *) die "--tier is 2 or 3" ;; esac
    if [ -n "$CURRENT" ] && [ "$CURRENT" != "$TIER" ]; then
        [ "$ACTION" = upgrade ] || die "this installation is Tier $CURRENT: change the tier with --upgrade --tier $TIER"
        CHANGED=1
    fi
    [ "$TIER" = 2 ] || [ -z "$GROUP_GIVEN" ] || die "--webhook-group is for Tier 2: Tier 3 has no comment webhooks"
}

main() {
    load_settings
    SAVED_TIER=$TIER
    CURRENT=$TIER TIER=
    parse "$@"
    # a stopped move: --upgrade finishes it, or with the tier it came from goes back from the tier it installed
    # (defaults.yaml.bak holds the operator's settings of that tier); the other actions work on the tier it
    # installed (the next review of the Tier 3 MR, 2026-12-26: they were refused, and going back stopped)
    if [ -n "$MOVE_FROM" ] && [ "$ACTION" = upgrade ]; then
        TIER=${TIER:-$SAVED_TIER}
        if [ "$TIER" = "$SAVED_TIER" ]; then CURRENT=$MOVE_FROM RESUMING=1; else BACK=1; fi
    elif [ -n "$MOVE_FROM" ]; then
        say "warning: the move from Tier $MOVE_FROM to Tier $SAVED_TIER is not finished: --upgrade finishes it"
    fi
    need docker $PLATFORM_COMMANDS
    choose_tier
    case $ACTION in install | upgrade) [ -z "$IMAGE" ] || pin_image ;; esac
    if [ "$TIER" = 3 ] && plain_http; then
        case $ACTION in install | upgrade) say "a test installation: plain HTTP is accepted (AI_REVIEW_ALLOW_PLAIN_HTTP=1), never in production" ;; esac
    fi
    case $ACTION in
    install)
        [ -n "$IMAGE" ] && [ -n "$GITLAB_URL" ] || die "--install needs --image and --gitlab-url"
        [ -n "$SERVICE_URL" ] || [ -n "${HOST-}" ] ||  # Kubernetes: https://HOST
            SERVICE_URL=$(asked "The service's address for GitLab and the developers' agents, e.g. https://ai-review.example.com")
        [ -n "$SERVICE_URL" ] || [ -n "${HOST-}" ] || die "--service-url is required"
        https_only
        [ "$TIER" = 3 ] || [ -n "$WEBHOOK_GROUP" ] ||
            WEBHOOK_GROUP=$(asked "GitLab group whose projects get the /ai-review comment webhooks (empty: none)")
        [ "$TIER" = 2 ] || { choose_oauth_group; choose_agents; }
        config_dir
        write_defaults
        check_defaults
        collect_secrets
        APPLYING=1
        platform_install
        retire_oauth_app
        save_settings
        [ "$TIER" = 3 ] || webhooks add
        DONE="Tier $TIER installed; the service runs" ;;
    upgrade)
        [ -f "$SETTINGS" ] || die "$SETTINGS is missing: run --install first"
        https_only
        [ "$TIER" = 2 ] || { choose_oauth_group; choose_agents; }
        # a move to Tier 2 removes the OAuth applications: their owner's token before anything changes (the
        # review of these fixes, 2026-12-26: it stopped after the restart)
        if [ "$TIER" = 2 ] && [ "$CURRENT" = 3 ] && [ -n "$OAUTH_APP$RETIRE_APPS" ]; then owner_token; fi
        if [ -n "$RESUMING$BACK" ]; then
            if [ -n "$RESUMING" ]; then
                say "finishing the move from Tier $CURRENT to Tier $TIER"
            else
                say "going back from the stopped move: Tier $CURRENT to Tier $TIER"
            fi
            tier_file_in_place
            [ -z "$ADAPTER$MODEL" ] || [ "$TIER" = 3 ] ||
                say "warning: --adapter and --model are not used: the Tier 2 settings are in $DEFAULTS; change them there"
        elif [ -n "$CHANGED" ]; then
            say "moving from Tier $CURRENT to Tier $TIER"
            write_defaults replace
        fi
        check_defaults
        # agents or callback ports changed (a move writes its defaults.yaml with the application)
        [ "$TIER" = 2 ] || { [ -n "$CHANGED" ] && [ -z "$RESUMING$BACK" ]; } || oauth_app "$DEFAULTS"
        collect_secrets
        # from here on the service may change: a move is recorded before it, so that a stop at any later
        # point is finished by --upgrade or undone by --upgrade --tier <the tier it came from> (the review of
        # these fixes, 2026-12-26: it was recorded only when the run made an OAuth application)
        APPLYING=1
        [ -z "$CHANGED" ] || MOVE_FROM=$CURRENT
        save_settings
        platform_upgrade
        if [ -n "$CHANGED" ] && [ "$CURRENT" = 2 ]; then  # Tier 2's comment webhooks: Tier 3 has none
            webhooks remove
            WEBHOOK_GROUP=
        fi
        [ -z "$CHANGED" ] || [ "$CURRENT" = 2 ] || remove_oauth_app  # Tier 3's OAuth application: Tier 2 has none
        retire_oauth_app
        MOVE_FROM=
        save_settings
        [ "$TIER" = 3 ] || webhooks add
        DONE="upgraded; the service runs as Tier $TIER" ;;
    verify | agent-pack)
        [ -f "$SETTINGS" ] || die "$SETTINGS is missing: run --install first"
        if [ "$ACTION" = verify ]; then
            verify
            DONE="the service answers as it should"
        else
            agent_pack
            DONE="the $AGENT pack is in $PROJECT: commit it"
        fi ;;
    uninstall)
        # every token first; the replaced OAuth applications before anything else changes; the webhooks and
        # the service; the application in use only once the service is gone. Whatever GitLab refuses stops it
        # with setup.env, which remembers what is left (the review of 2026-12-26: the webhooks went before a
        # missing token stopped it, a refused application was forgotten, then the one in use went first)
        [ -f "$SETTINGS" ] || die "$SETTINGS is missing: nothing to uninstall"
        [ -z "$OAUTH_APP$RETIRE_APPS" ] || owner_token
        [ -z "$WEBHOOK_GROUP" ] || maintainer_token
        retire_oauth_app
        save_settings
        [ -z "$RETIRE_APPS" ] || die "GitLab OAuth applications are still to remove ($RETIRE_APPS): $SETTINGS keeps" \
            "them; run --uninstall again once they can be removed"
        webhooks remove
        platform_uninstall
        remove_oauth_app
        rm -f "$SETTINGS"
        DONE="uninstalled; $DEFAULTS is kept" ;;
    esac
}
