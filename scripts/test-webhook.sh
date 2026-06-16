#!/usr/bin/env bash
# Simulate a GitHub pull_request webhook against the listener, including a valid
# HMAC signature. Useful for demoing the pipeline end-to-end without GitHub.
#
# Usage:
#   WEBHOOK_URL=https://<route-host>/webhook/github \
#   WEBHOOK_SECRET=mysecret \
#   ./scripts/test-webhook.sh
set -euo pipefail

WEBHOOK_URL="${WEBHOOK_URL:-http://localhost:8080/webhook/github}"
WEBHOOK_SECRET="${WEBHOOK_SECRET:-}"
PAYLOAD_FILE="${PAYLOAD_FILE:-$(dirname "$0")/sample-pr-event.json}"

body="$(cat "$PAYLOAD_FILE")"

if [[ -n "$WEBHOOK_SECRET" ]]; then
  sig="sha256=$(printf '%s' "$body" | openssl dgst -sha256 -hmac "$WEBHOOK_SECRET" | awk '{print $2}')"
else
  sig=""
fi

curl -sS -X POST "$WEBHOOK_URL" \
  -H "Content-Type: application/json" \
  -H "X-GitHub-Event: pull_request" \
  ${sig:+-H "X-Hub-Signature-256: $sig"} \
  --data-binary "$body"
echo
