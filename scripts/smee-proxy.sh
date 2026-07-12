#!/usr/bin/env bash
# Forward GitHub webhooks from SMEE.io to the local orchestrator.
#
# Prerequisites:
#   - Node.js / npx
#   - Orchestrator running on localhost:8000
#   - A SMEE channel (https://smee.io/new)
#   - GitHub webhook Payload URL set to that SMEE channel
#
# Usage:
#   SMEE_URL=https://smee.io/<your-channel> ./scripts/smee-proxy.sh
#   SMEE_URL=https://smee.io/<your-channel> TARGET=http://localhost:8000/webhook ./scripts/smee-proxy.sh

set -euo pipefail

if [[ -z "${SMEE_URL:-}" ]]; then
  echo "error: SMEE_URL is required (create a channel at https://smee.io/new)" >&2
  echo "usage: SMEE_URL=https://smee.io/<channel> $0" >&2
  exit 1
fi

TARGET="${TARGET:-http://localhost:8000/webhook}"

echo "SMEE channel: ${SMEE_URL}"
echo "Forwarding to: ${TARGET}"
echo "GitHub webhook Payload URL should be: ${SMEE_URL}"
echo "Press Ctrl+C to stop."
echo

exec npx --yes smee-client --url "${SMEE_URL}" --target "${TARGET}"
