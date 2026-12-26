#!/usr/bin/env bash
# Open or update the release PR from `test` into `main`.
# Never reads `dev`; `test` holds the frozen candidate approved by promote-to-test.
set -euo pipefail

TMP=$(mktemp -d "${RUNNER_TEMP:-/tmp}/promote-to-main.XXXXXX")
trap 'rm -rf "$TMP"' EXIT

git fetch origin main test
AHEAD=$(git rev-list --count origin/main..origin/test)
echo "test is $AHEAD commit(s) ahead of main"

if [ "$AHEAD" -eq 0 ]; then
  echo "nothing to promote"
  exit 0
fi

# Build the release PR body without silently truncating large releases.
git log --no-merges --format='- `%h` %s — %an' origin/main..origin/test > "$TMP/commits.txt"
TOTAL=$(wc -l < "$TMP/commits.txt" | tr -d ' ')
{
  echo "## What would go to main along with it ($AHEAD commit(s))"
  echo
  head -n 200 "$TMP/commits.txt"
  if [ "$TOTAL" -gt 200 ]; then
    echo
    echo "> **And $((TOTAL - 200)) more commits, not listed here.**"
    echo "> In full under *Files changed* or with"
    echo "> \`git log --no-merges origin/main..origin/test\`."
  fi
  echo
  echo "### Who is involved in it"
  git log --no-merges --format='%an' origin/main..origin/test > "$TMP/authors.txt"
  sort "$TMP/authors.txt" | uniq -c | sort -rn
} > "$TMP/body.md"

# Filter `head=owner:test` server-side and double-check head repo full_name
# so fork PRs named `test` cannot match or crowd out the internal release PR.
EXISTING=$(gh api \
  "repos/$GITHUB_REPOSITORY/pulls?state=open&base=main&head=$GITHUB_REPOSITORY_OWNER:test&per_page=100" \
  --jq '[.[] | select(.head.repo.full_name == env.GITHUB_REPOSITORY)][0].number // empty')

TITLE="release: test -> main ($AHEAD commits)"
if [ -n "$EXISTING" ]; then
  gh pr edit "$EXISTING" --title "$TITLE" --body-file "$TMP/body.md"
  echo "PR #$EXISTING updated"
  PR="$EXISTING"
else
  URL=$(gh pr create --base main --head test --title "$TITLE" --body-file "$TMP/body.md")
  echo "PR created: $URL"
  PR="${URL##*/}"
fi

if [ "${AUTO_MERGE:-false}" = "true" ]; then
  gh pr merge "$PR" --merge
else
  echo "::notice::PR #$PR is open. This state has passed the gate between dev and test."
  echo "::notice::The merge stays manual on purpose: it would bring $AHEAD commit(s) to main."
fi
