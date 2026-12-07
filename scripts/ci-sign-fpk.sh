#!/usr/bin/env bash
set -euo pipefail
set +x

platform=$1
unsigned=$2
signed=$3
payload_root=$4
if [[ -z "${FPK_SIGNING_KEY_PEM:-}" || -z "${FPK_SIGNING_CERT_PEM:-}" ]]; then
    echo "::error::Configure the $platform signing key and certificate secrets."
    exit 1
fi

(
    umask 077
    signing_dir=$(mktemp -d "$RUNNER_TEMP/fpk-signing.XXXXXX")
    trap 'rm -f -- "$signing_dir/developer.key" "$signing_dir/developer.crt"; rmdir -- "$signing_dir"' EXIT
    printf '%s\n' "$FPK_SIGNING_KEY_PEM" > "$signing_dir/developer.key"
    printf '%s\n' "$FPK_SIGNING_CERT_PEM" > "$signing_dir/developer.crt"
    unset FPK_SIGNING_KEY_PEM FPK_SIGNING_CERT_PEM
    python -B scripts/sign_fpk.py "$unsigned" "$signed" \
        --platform "$platform" --payload-root "$payload_root" \
        --key "$signing_dir/developer.key" --cert "$signing_dir/developer.crt"
)
