#!/usr/bin/env bash
# Forward GitHub webhooks from SMEE.io to the local orchestrator.
#
# Prerequisites:
#   - Node.js / npx
#   - Orchestrator running on localhost:8000
#   - GitHub webhook Payload URL set to the SMEE channel below
#
# Usage:
#   ./scripts/smee-proxy.sh
#   SMEE_URL=https://smee.io/other TARGET=http://localhost:8000/webhook ./scripts/smee-proxy.sh

set -euo pipefail

SMEE_URL="${SMEE_URL:-https://smee.io/xxx}"
TARGET="${TARGET:-http://localhost:8000/webhook}"

echo "SMEE channel: ${SMEE_URL}"
echo "Forwarding to: ${TARGET}"
echo "GitHub webhook Payload URL should be: ${SMEE_URL}"
echo "Press Ctrl+C to stop."
echo

exec npx --yes smee-client --url "${SMEE_URL}" --target "${TARGET}"
