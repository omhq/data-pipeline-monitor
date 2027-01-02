#!/usr/bin/env bash
# Runs on the server. Swaps in a new image, and goes back if it does not start.
set -euo pipefail

name=data-pipeline-monitor
folder=/srv/$name
image=$1
region=$2

start() {
    docker run --detach --name "$name" --restart unless-stopped --init \
        --read-only --tmpfs /tmp --cap-drop ALL \
        --security-opt no-new-privileges:true \
        --memory 1g --cpus 1 --pids-limit 128 \
        --volume "$name:/data" --volume "$name-access:/access:ro" \
        --volume "$folder/$1:/config:ro" \
        "$2" > /dev/null
}

# Terraform decides what the server's own role may read, so its connector
# follows. Connectors that you added yourself stay as they are.
connect() {
    docker run --rm --interactive --network none --read-only --tmpfs /tmp \
        --cap-drop ALL --security-opt no-new-privileges:true \
        --volume "$name:/data" --volume "$name-access:/access" \
        --volume "$folder/config:/config:ro" \
        "$image" connect aws < "$folder/config/connector.yaml"
}

healthy() {
    local state

    for _ in {1..60}; do
        state=$(docker inspect --format '{{.State.Health.Status}}' "$name")
        [[ "$state" == healthy ]] && return 0
        [[ "$state" == unhealthy ]] && return 1
        sleep 3
    done

    return 1
}

aws ecr get-login-password --region "$region" |
    docker login --username AWS --password-stdin "${image%%/*}" > /dev/null 2>&1
docker pull --quiet "$image"
docker logout "${image%%/*}" > /dev/null

previous=$(docker inspect --format '{{.Config.Image}}' "$name" 2> /dev/null || true)
docker rm --force "$name" > /dev/null 2>&1 || true
rm -rf "$folder/previous"
[[ -d "$folder/config" ]] && mv "$folder/config" "$folder/previous"
mv "$folder/next" "$folder/config"

if connect && start config "$image" && healthy; then
    docker image prune --all --force > /dev/null
    echo 'The monitor is running.'
    exit 0
fi

echo 'The new version did not start. Its last messages:' >&2
docker logs --tail 20 "$name" >&2 || true

if [[ -n "$previous" && -d "$folder/previous" ]]; then
    docker rm --force "$name" > /dev/null 2>&1 || true
    rm -rf "$folder/config"
    mv "$folder/previous" "$folder/config"
    start config "$previous"
    echo 'The previous version is running again.' >&2
fi

exit 1
