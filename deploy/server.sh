#!/usr/bin/env bash
set -euo pipefail

name=data-pipeline-monitor
root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
action=${1:-}
shift || true

fail() {
    printf '%s\n' "$1" >&2
    exit 1
}

output() {
    terraform -chdir="$root/infra/monitor" output "$@"
}

cloud() {
    aws "$@" --profile "$AWS_PROFILE" --region "$region" --no-cli-pager
}

[[ -n "${AWS_PROFILE:-}" && "$AWS_PROFILE" != default ]] ||
    fail 'Set AWS_PROFILE to the profile for this project, not default.'
[[ -n "${SSH_KEY:-}" ]] || fail 'Set SSH_KEY to the private key for the server.'

region=$(output -raw region 2> /dev/null || true)
[[ "$region" =~ ^[a-z0-9-]+$ ]] || fail 'Create the server with Terraform first.'
account=$(output -raw account_id)
instance=$(output -raw instance_id)

# Check the account before touching anything.
[[ "$(cloud sts get-caller-identity --query Account --output text)" == "$account" ]] ||
    fail 'This AWS profile belongs to a different account.'

# The address can change when the server is stopped and started.
address=$(cloud ec2 describe-instances --instance-ids "$instance" --output text \
    --query 'Reservations[0].Instances[0].PublicIpAddress')
[[ "$address" =~ ^[0-9.]+$ ]] || fail 'The server has no address. Is it running?'

server() {
    ssh -i "$SSH_KEY" -o IdentitiesOnly=yes -o ConnectTimeout=10 \
        -o StrictHostKeyChecking=accept-new -o HostKeyAlias="$instance" \
        -o UserKnownHostsFile="$root/.local/known_hosts" \
        "ec2-user@$address" "$@"
}

deploy() {
    local repository image staged
    repository=$(output -raw repository_url)
    image="$repository:$(date -u +%Y%m%d-%H%M%S)"
    staged=$(mktemp -d)
    # shellcheck disable=SC2064
    trap "rm -rf -- '$staged'" EXIT

    # The server gets its own settings. Your local AWS sign-in stays here.
    output -json settings > "$staged/settings.yaml"
    output -json connector > "$staged/connector.yaml"
    chmod 755 "$staged"
    chmod 644 "$staged"/*

    # Check with a build for this computer, before anything is sent.
    docker build --target monitor --tag "$name" "$root"
    docker run --rm --network none --volume "$staged:/config:ro" \
        --entrypoint /bin/sh "$name" -c \
        'python=/opt/monitor/bin/python
        $python -m monitor connect aws < /config/connector.yaml &&
        $python -m monitor settings'
    docker build --platform linux/amd64 --provenance=false --target monitor \
        --tag "$image" "$root"

    cloud ecr get-login-password |
        docker login --username AWS --password-stdin "${repository%%/*}"
    docker push "$image"

    # A new server is still installing Docker for its first minute.
    server cloud-init status --wait > /dev/null ||
        fail 'The server did not finish setting up. Try make server-ssh.'

    tar --no-xattrs -C "$staged" -czf - settings.yaml connector.yaml |
        server "rm -rf /srv/$name/next && mkdir -p /srv/$name/next && tar --no-same-owner -xzf - -C /srv/$name/next"
    server bash -s -- "$image" "$region" < "$root/deploy/activate.sh"
}

# Only this container can change what the monitor may read.
change_connector() {
    local image
    image=$(server docker inspect --format '{{.Config.Image}}' "$name")
    server docker run --rm --interactive --network none --read-only \
        --tmpfs /tmp --cap-drop ALL --security-opt no-new-privileges:true \
        --volume "$name:/data" --volume "$name-access:/access" \
        --volume "/srv/$name/config:/config:ro" \
        "$image" "$(printf '%q ' "$@")"
}

mkdir -p "$root/.local"

case "$action" in
    deploy) deploy ;;
    monitor) server docker exec --interactive "$name" /opt/monitor/bin/python -m monitor "$(printf '%q ' "$@")" ;;
    connect | disconnect) change_connector "$action" "$@" ;;
    logs) server docker logs --tail 200 --follow "$name" ;;
    stop) server docker stop "$name" ;;
    start) server docker start "$name" ;;
    ssh) server ;;
    *) fail 'Choose deploy, monitor, connect, disconnect, logs, stop, start, or ssh.' ;;
esac
