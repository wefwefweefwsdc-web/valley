#!/bin/sh
# Deploy the SAT USTAMA referral bot to the sat-ustama-bot Railway service.
# Only one poller may use a bot token, so the service must stay at one replica.
set -e
cd "$(dirname "$0")/.."
out=$(mktemp -d)
trap 'rm -rf "$out"' EXIT
cp -r app pyproject.toml constraints.txt "$out"/
cp deploy/bot/Dockerfile deploy/bot/railway.json "$out"/
find "$out" -name __pycache__ -prune -exec rm -rf {} +
cd "$out"
railway up --service sat-ustama-bot --detach "$@"
