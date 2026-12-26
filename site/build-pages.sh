#!/usr/bin/env bash
# Builds everything GitHub Pages publishes into site/dist: the landing page, the documentation and, when the
# repository has docs/slides (the public repository does), the slide deck under /slides/. Then checks every link.
# Used by the CI site job and by the public repository's Pages workflow, so the two build the same thing.
#   SITE_URL, SITE_BASE   where the site is served (default https://juice91.github.io and /durable)
#   CF_BEACON_TOKEN       optional: the Cloudflare Web Analytics token; without it no page carries a beacon
# Needs Node 22, pnpm 9 and uv (the API reference comes from the OpenAPI schema).
set -euo pipefail
site="$(cd "$(dirname "$0")" && pwd)"
cd "$site"
pnpm install --frozen-lockfile
# A dist/ left by an earlier build (with another token) would fail the pre-build test run.
rm -rf dist
pnpm test
pnpm build
if [ -d ../docs/slides ]; then
  rm -rf dist/slides
  cp -R ../docs/slides dist/slides
fi
# The deck is copied in as it is, so the analytics beacon is added after the copy, to the whole of dist.
node scripts/beacon.mjs inject dist
pnpm check-links
SITE_REQUIRE_DIST=1 node --test tests/dist.test.mjs
