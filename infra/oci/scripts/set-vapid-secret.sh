#!/usr/bin/env bash
# Generates a new web push VAPID key pair and stores it in the Vault secret
# alter-tracker-backend-vapid as JSON (public_key, private_key).
# Prints only the public key: the private key goes straight to Vault.
# The next deploy picks it up. A new pair invalidates every subscription:
# Velvet subscribes again on its next load, and the old ones are deleted
# when the push service answers 404/410.
#
# Usage: infra/oci/scripts/set-vapid-secret.sh "$(tofu -chdir=infra/oci output -raw vapid_secret_id)"
set -euo pipefail

secret_id="${1:?Usage: set-vapid-secret.sh <vapid secret ocid>}"

b64url() { base64 -w0 | tr '+/' '-_' | tr -d '='; }

pem="$(openssl ecparam -name prime256v1 -genkey -noout | openssl pkcs8 -topk8 -nocrypt)"
private_key="$(printf '%s\n' "$pem" | openssl pkcs8 -topk8 -nocrypt -outform DER | b64url)"
public_key="$(printf '%s\n' "$pem" | openssl ec -pubout -conv_form uncompressed -outform DER 2>/dev/null | tail -c 65 | b64url)"
unset pem

if [[ ${#public_key} -ne 87 ]]; then
  echo "Cannot set the VAPID secret: unexpected public key length ${#public_key}, expected 87." >&2
  exit 1
fi

oci vault secret update-base64 --secret-id "$secret_id" \
  --secret-content-content "$(jq -nc --arg public_key "$public_key" --arg private_key "$private_key" '$ARGS.named' | base64 -w0)" \
  --query 'data."lifecycle-state"' --raw-output
unset private_key
echo "VAPID public key: $public_key"
