#!/usr/bin/env bash
# Sync commits from `main` back into `dev` through an audited PR (dev-schutz
# forbids direct pushes). On conflict, open a single PR from `sync/main-to-dev`
# (never `head=main`, so UI conflict resolution can never write unreleased `dev`
# commits onto `main`).
set -euo pipefail

TMP=$(mktemp -d "${RUNNER_TEMP:-/tmp}/sync-main-to-dev.XXXXXX")
trap 'rm -rf "$TMP"' EXIT

git config user.name "airforce-sync-bot"
git config user.email "sync-bot@api.airforce"

git fetch origin main dev
AHEAD=$(git rev-list --count origin/dev..origin/main)
echo "main is $AHEAD commit(s) ahead of dev"

if [ "$AHEAD" -eq 0 ]; then
  echo "nothing to do"
  exit 0
fi

if git merge --no-edit origin/main -m "chore: sync dev with main ($AHEAD commits)"; then
  AUTO_BRANCH="sync/auto-main-to-dev"
  TARGET_SHA=$(git rev-parse HEAD)
  git push -f origin "HEAD:refs/heads/$AUTO_BRANCH"

  NR=$(gh pr list --base dev --head "$AUTO_BRANCH" --state open \
    --json number,isCrossRepository,headRefOid \
    --jq ".[] | select(.isCrossRepository == false and .headRefOid == \"$TARGET_SHA\") | .number" \
    | head -n 1)

  if [ -z "$NR" ]; then
    gh pr create --base dev --head "$AUTO_BRANCH" \
      --title "chore: sync dev with main ($AHEAD commits)" \
      --body "Automatic sync from main to dev, $AHEAD commit(s). Merged immediately - the PR is the trail, not a gate."
    NR=$(gh pr list --base dev --head "$AUTO_BRANCH" --state open \
      --json number,isCrossRepository,headRefOid \
      --jq ".[] | select(.isCrossRepository == false and .headRefOid == \"$TARGET_SHA\") | .number" \
      | head -n 1)
  fi

  if [ -z "$NR" ]; then
    echo "::error::Could neither find nor create a PR for $AUTO_BRANCH." >&2
    exit 1
  fi

  BASE=$(gh pr view "$NR" --json baseRefName --jq .baseRefName)
  if [ "$BASE" != "dev" ]; then
    echo "::error::PR #$NR targets '$BASE', not dev. No merge." >&2
    exit 1
  fi

  gh pr merge "$NR" --merge --delete-branch --match-head-commit "$TARGET_SHA"

  git fetch origin dev
  if ! git merge-base --is-ancestor "$TARGET_SHA" origin/dev; then
    echo "::error::Merge reported, but $TARGET_SHA is not on dev." >&2
    exit 1
  fi
  exit 0
fi

git merge --abort || true

SYNC_BRANCH="sync/main-to-dev"
EXISTING=$(gh api \
  "repos/$GITHUB_REPOSITORY/pulls?state=open&base=dev&head=$GITHUB_REPOSITORY_OWNER:$SYNC_BRANCH&per_page=100" \
  --jq '[.[] | select(.head.repo.full_name == env.GITHUB_REPOSITORY)] | length')

if [ "$EXISTING" -gt 0 ]; then
  echo "a conflict PR already exists, not opening a second one"
  exit 0
fi

git push -f origin "origin/main:refs/heads/$SYNC_BRANCH"
cat > "$TMP/pr-body.md" <<'END'
The automatic sync main -> dev failed on a conflict.

As long as this PR is open, every new branch off dev builds on a state
that does not know the work on main — including the daily bot commits
and everything that went straight to main via a release.

Please resolve and merge by hand. The job runs by itself again
afterwards.

## When resolving: check the direction, do not guess the side

`main` carries **patches on top of the prod snapshot**, `dev` the
further developed version of the same work. In the files that
collide, `dev` is therefore almost always the **newer** side - anyone
resolving reflexively onto `main` reverts finished work without it
being noticed.

Cross-check before merging, per conflicting file:

```
git diff origin/dev origin/main -- <file>
```

What exists only on `main` is, in case of doubt, the **older** form -
check whether `dev` already has the same thing under a different name
before anything is taken over.
END

gh pr create --base dev --head "$SYNC_BRANCH" \
  --title "dev is behind main — the merge needs a human" \
  --body-file "$TMP/pr-body.md"
