#!/usr/bin/env bash
# The Studio guard tests: tests that read the source tree instead of importing what they check, so
# `vitest --changed` (the import graph) does not select them when a pull request breaks one. CI runs
# them on every pull request (ci.yml, job `studio-guards`).
#
#   studio-guards.sh          check the lists below, then run them
#   studio-guards.sh --check  check the lists only (no pnpm needed)
#
# The check fails when a test file walks a directory (readdirSync) and is in neither list, or when a
# listed file or describe title is gone: a new guard cannot be forgotten, nor a renamed one skipped.
set -euo pipefail

cd "${STUDIO_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)/apps/studio}"

# Run whole: each takes seconds at most.
files=(
  src/app/shell.test.ts
  src/components/settings/browserData.test.ts
  src/components/shared/DataList.phone.acceptance.test.tsx
  src/components/theme/theme.acceptance.test.tsx
  src/components/ui/ui.acceptance.test.tsx
  src/lib/agui/dependencies.acceptance.test.ts
  src/lib/format.test.ts
  src/lib/pages.test.ts
  src/lib/routes/legacy.test.ts
  src/lib/routes/routes.acceptance.test.ts
  src/lib/runKinds.test.ts
  src/test/a11y.guard.test.ts
  src/test/approvalCardPage.test.ts
  src/test/contrast.test.ts
  src/test/language.test.ts
  src/test/layout-guard.test.ts
  src/test/no-hardcoded-colors.test.tsx
  src/test/reactFlowAttribution.test.ts
  src/test/readme.test.ts
  src/test/safe-markdown.guard.test.ts
  src/test/selectable.guard.test.ts
  src/test/tailwind-dark-variant.test.ts
  src/test/testid-inventory.test.ts
)

# Slow files (they render pages) with one scanning `describe` each, as "file|title": only it runs.
scans=(
  "src/app/metrics/metrics-overview.acceptance.test.tsx|Phone width (400 px): class scan of the metrics components"
  "src/app/workflows/workflows.acceptance.layout.test.tsx|no hard-coded colours in the workflow code"
  "src/components/agentPage/chat.acceptance.test.tsx|no hard-coded colours in the chat"
  "src/components/frame/frame.acceptance.test.tsx|no Mastra branding in the frame or the nav registry"
  "src/test/a11y.pages.test.tsx|PAGES covers every page route in app/"
)

problems=0
problem() { echo "studio-guards: $1" >&2; problems=1; }

scan_files=()
titles=()
for entry in "${scans[@]}"; do
  file="${entry%%|*}"
  title="${entry#*|}"
  scan_files+=("$file")
  # The title as a regular expression for vitest -t.
  titles+=("$(printf '%s' "$title" | sed 's/[][\\.*^$+?(){}|]/\\&/g')")
  grep -Fq "describe(\"${title}\"" "$file" 2>/dev/null || problem "${file} has no describe(\"${title}\")"
done
for file in "${files[@]}"; do
  [[ -f "$file" ]] || problem "${file} does not exist"
done
listed="$(printf '%s\n' "${files[@]}" "${scan_files[@]}")"
while IFS= read -r file; do
  grep -Fxq "$file" <<<"$listed" || problem "${file} walks the source tree: add it to scripts/ci/studio-guards.sh"
done < <(grep -rl --include='*.test.ts' --include='*.test.tsx' 'readdirSync' src | sort)
((problems == 0)) || exit 1
[[ "${1:-}" == "--check" ]] && exit 0

pnpm exec vitest run "${files[@]}"
pattern="$(IFS='|'; echo "${titles[*]}")"
pnpm exec vitest run "${scan_files[@]}" -t "$pattern"
