#!/bin/bash
set -euo pipefail

PROJECT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
export SMELT_FACTORY_NAME="${SMELT_FACTORY_NAME:-smelt-api}"
export SMELT_FACTORY_PORT="${SMELT_FACTORY_PORT:-8000}"
export SMELT_IMAGE="${SMELT_IMAGE:-smelt_factory}"
export SMELT_AGENT_IMAGE="${SMELT_AGENT_IMAGE:-smelt_agent}"

cleanup_containers() {
    local action=$1 phase=$2 rows id name role session image remaining
    rows="$(docker container ls -a --no-trunc --format '{{.ID}}|{{.Names}}|{{.Label "smelt.role"}}|{{.Label "smelt.session"}}')"
    while IFS='|' read -r id name role session; do
        [[ -n "$id" ]] || continue
        case "$phase" in
            rebuild) [[ "$role" == rebuild && "$name" == "$SMELT_FACTORY_NAME-rebuild" ]] || continue ;;
            factory)
                [[ "$role" == factory ]] || continue
                [[ "$name" == "$SMELT_FACTORY_NAME" || "$name" == "$SMELT_FACTORY_NAME-previous-"* ]] || continue ;;
            workers)
                if [[ -z "$session" && "$role" != test ]]; then
                    [[ "$name" == subagent_* ]] || continue
                    image="$(docker container inspect --format '{{.Config.Image}}' "$id")"
                    [[ "${image%:latest}" == "${SMELT_IMAGE%:latest}" || "${image%:latest}" == "${SMELT_AGENT_IMAGE%:latest}" ]] || continue
                fi ;;
        esac
        # Auto-removed workers can disappear during graceful shutdown.
        if ! docker container "$action" "$id"; then
            remaining="$(docker container ls -aq --filter "id=$id")"
            [[ -z "$remaining" ]] || return 1
        fi
    done <<< "$rows"
}

if [[ "${1:-}" == stop || "${1:-}" == delete ]]; then
    # Stop launchers first, then rediscover any remaining workers.
    cleanup_containers stop rebuild
    cleanup_containers stop factory
    cleanup_containers stop workers
    if [[ "$1" == delete ]]; then
        for phase in rebuild factory workers; do
            cleanup_containers rm "$phase"
        done
        for image in "$SMELT_AGENT_IMAGE" "$SMELT_IMAGE"; do
            existing="$(docker image ls -q -- "$image")"
            if [[ -n "$existing" ]]; then
                docker image rm -- "$image"
            fi
        done
    fi
    exit 0
fi

worker_env=(
    -e SMELT_PROVIDER -e SMELT_MODEL -e SMELT_PI_MODELS_PATH
    -e SMELT_AGENT_NETWORK -e SMELT_AGENT_ALLOW_SHELL -e SMELT_AGENT_ALLOW_APT
    -e SMELT_AGENT_CREDENTIAL_NAMES
)
if [[ -n "${SMELT_AGENT_CREDENTIAL_NAMES:-}" ]]; then
    IFS=, read -r -a credential_names <<< "$SMELT_AGENT_CREDENTIAL_NAMES"
    for name in "${credential_names[@]}"; do
        name="${name//[[:space:]]/}"
        if [[ ! "$name" =~ ^[a-zA-Z_][a-zA-Z_0-9]*$ ]]; then
            echo "Invalid SMELT_AGENT_CREDENTIAL_NAMES entry" >&2
            exit 1
        fi
        worker_env+=(-e "$name")
    done
fi

start_factory() {
    docker run -d --name "$SMELT_FACTORY_NAME" --label smelt.role=factory --stop-timeout 70 \
        -p "127.0.0.1:$SMELT_FACTORY_PORT:8000" \
        -e SMELT_FACTORY_NAME -e SMELT_FACTORY_PORT -e SMELT_IMAGE -e SMELT_AGENT_IMAGE \
        -e SMELT_LOCAL_DEVELOPMENT=true -e SMELT_FACTORY_WORKER=true -e SMELT_DB_PATH=/data/history_vault.db \
        "${worker_env[@]}" \
        "$@" "$SMELT_IMAGE"
}

wait_for_factory() {
    for attempt in {1..30}; do
        if docker exec "$SMELT_FACTORY_NAME" python -c \
            'from urllib.request import urlopen; urlopen("http://127.0.0.1:8000/api/access", timeout=1).close()' \
            >/dev/null 2>&1; then
            return 0
        fi
        sleep 1
    done
    return 1
}

factory_image() {
    local role
    role="$(docker inspect --format '{{index .Config.Labels "smelt.role"}}' "$SMELT_FACTORY_NAME")"
    if [[ "$role" != factory ]]; then
        echo "Expected a factory started by factory.sh: $SMELT_FACTORY_NAME" >&2
        return 1
    fi
    docker inspect --format '{{.Image}}' "$SMELT_FACTORY_NAME"
}

replace_factory() {
    local backup="$SMELT_FACTORY_NAME-previous-$(date +%s)"
    if [[ $# -eq 0 ]]; then
        set -- --volumes-from "$backup"
    fi
    docker rename "$SMELT_FACTORY_NAME" "$backup"
    if ! docker stop "$backup"; then
        docker rename "$backup" "$SMELT_FACTORY_NAME"
        return 1
    fi
    if start_factory "$@" && wait_for_factory; then
        docker rm "$backup"
    else
        docker rm -f "$SMELT_FACTORY_NAME" >/dev/null 2>&1 || true
        docker rename "$backup" "$SMELT_FACTORY_NAME"
        docker start "$SMELT_FACTORY_NAME"
        echo "Factory replacement failed. The previous container was restarted." >&2
        return 1
    fi
}

case "${1:-start}" in
    start)
        mounts=(
            --mount "type=bind,source=$PROJECT_DIR,target=/workspace/smelt,readonly"
            --mount "type=bind,source=${SMELT_DOCKER_SOCKET:-/var/run/docker.sock},target=/var/run/docker.sock"
        )
        if [[ -n "${SMELT_PI_MODELS_PATH:-}" ]]; then
            models_dir="$(cd -- "$(dirname -- "$SMELT_PI_MODELS_PATH")" && pwd)"
            models_file="$models_dir/$(basename -- "$SMELT_PI_MODELS_PATH")"
            test -f "$models_file"
            mounts+=(--mount "type=bind,source=$models_file,target=/run/smelt/models.json,readonly"
                -e SMELT_PI_MODELS_PATH=/run/smelt/models.json)
        fi
        if docker container inspect "$SMELT_FACTORY_NAME" >/dev/null 2>&1; then
            factory_image >/dev/null
            existing_volume="$(docker inspect --format '{{range .Mounts}}{{if eq .Destination "/data"}}{{.Name}}{{end}}{{end}}' "$SMELT_FACTORY_NAME")"
            replace_factory "${mounts[@]}" \
                --mount "type=volume,source=${SMELT_FACTORY_VOLUME:-${existing_volume:-smelt-data}},target=/data"
        else
            start_factory "${mounts[@]}" \
                --mount "type=volume,source=${SMELT_FACTORY_VOLUME:-smelt-data},target=/data"
            wait_for_factory
        fi
        ;;
    rebuild)
        current_image="$(factory_image)"
        docker run -d --rm --label smelt.role=rebuild --name "$SMELT_FACTORY_NAME-rebuild" \
            --volumes-from "$SMELT_FACTORY_NAME" \
            -e SMELT_FACTORY_NAME -e SMELT_FACTORY_PORT -e SMELT_IMAGE -e SMELT_AGENT_IMAGE \
            "${worker_env[@]}" \
            --entrypoint bash "$current_image" /workspace/smelt/factory.sh replace
        ;;
    replace)
        factory_image >/dev/null
        bash "$PROJECT_DIR/build.sh"
        replace_factory
        ;;
    *)
        echo "Usage: bash factory.sh [start|rebuild|stop|delete]" >&2
        exit 2
        ;;
esac
