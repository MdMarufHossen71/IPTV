#!/usr/bin/env bash
# Deploy the staged static site to Cloudflare Pages (project "iptv").
# Credentials come only from environment (GitHub secrets); never printed.
set -euo pipefail

PROJECT="${CLOUDFLARE_PAGES_PROJECT_NAME:-iptv}"
BRANCH="${CF_BRANCH:-main}"
SITE="${1:-_site}"
WRANGLER_VERSION="${WRANGLER_VERSION:-4.177.0}"

: "${CLOUDFLARE_API_TOKEN:?CLOUDFLARE_API_TOKEN is not set}"
: "${CLOUDFLARE_ACCOUNT_ID:?CLOUDFLARE_ACCOUNT_ID is not set}"

if [ ! -f "$SITE/index.html" ]; then
  echo "::error::$SITE/index.html is missing; refusing to deploy."
  exit 1
fi
if [ -z "$(find "$SITE" -type f -print -quit)" ]; then
  echo "::error::$SITE is empty; refusing to deploy."
  exit 1
fi
for required in index.html player.html channels.json playlist.m3u playlist-all.m3u epg.xml data/catalog.json assets/js/player.js assets/css/style.css; do
  if [ ! -f "$SITE/$required" ]; then
    echo "::error::Required staged artifact missing: $required"
    exit 1
  fi
done

echo "Deploying $SITE to Pages project '$PROJECT' (branch $BRANCH, account ${CLOUDFLARE_ACCOUNT_ID:0:4}****)"
set +e
OUTPUT="$(npx --yes "wrangler@${WRANGLER_VERSION}" pages deploy "$SITE" \
  --project-name="$PROJECT" --branch="$BRANCH" 2>&1)"
STATUS=$?
set -e
printf '%s\n' "$OUTPUT"
printf '%s\n' "$OUTPUT" >> "${GITHUB_STEP_SUMMARY:-/dev/null}"
if [ "$STATUS" -ne 0 ]; then
  echo "::error::Cloudflare Pages deployment failed (wrangler exit $STATUS)."
  exit "$STATUS"
fi
URL="$(printf '%s\n' "$OUTPUT" | grep -Eo 'https://[^ )]+\.pages.dev[^ )]*' | tail -n 1 || true)"
if [ -n "${URL:-}" ]; then
  echo "Deployment URL: $URL"
  echo "url=$URL" >> "${GITHUB_OUTPUT:-/dev/null}"
else
  echo "::warning::Wrangler succeeded but no .pages.dev URL was captured; verify in the Cloudflare dashboard."
fi
