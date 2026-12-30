#!/usr/bin/env bash
# Copies one AWS profile's temporary sign-in for the local container.
set -euo pipefail
umask 077

if [[ -z "${AWS_PROFILE:-}" || "$AWS_PROFILE" == default ]]; then
    printf '%s\n' 'Set AWS_PROFILE to the profile to use, not default.' >&2
    exit 1
fi

# Only you can open .local/monitor. The container is given just the config folder.
folder=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/.local/monitor
mkdir -p "$folder/config"
chmod 700 "$folder"
chmod 755 "$folder/config"
staged=$(mktemp "$folder/aws.XXXXXX")
trap 'rm -f -- "$staged"' EXIT

if ! env -u AWS_ACCESS_KEY_ID -u AWS_SECRET_ACCESS_KEY -u AWS_SESSION_TOKEN \
    aws configure export-credentials --profile "$AWS_PROFILE" \
    --format process > "$staged" 2> /dev/null; then
    printf '%s\n' "Could not sign in. Try: aws sso login --profile $AWS_PROFILE" >&2
    exit 1
fi

chmod 644 "$staged"
mv -f -- "$staged" "$folder/config/aws.json"
