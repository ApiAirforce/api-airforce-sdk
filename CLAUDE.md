# CLAUDE.md — Airforce API SDKs

Entry point for Claude Code and similar agent tooling working in this repo.
Everything below is also useful to a human contributor.

## What lives here

One SDK per language, each self-contained in its own directory:

`csharp/` · `dart/` · `go/` · `java/` · `php/` · `python/` · `rust/` ·
`typescript/`

`docs/API_SURFACE.md` is the shared contract. **Treat it as the source of truth:**
when the surface changes, every SDK follows, and a change that lands in one
language only is a bug — users compare them side by side.

## Branch model: `dev` → `test` → `main`

- **`dev` accepts merged pull requests only** (2026-08-25). The path is:
  issue -> branch `<kind>/<nr>-<slug>` -> PR saying `Fixes #<nr>` -> bot review
  on the PR -> merge. A direct push is rejected with `GH013`.
- **The escape hatch stays open**: `dev` carries **no** required checks. You can
  open a PR and merge it immediately - red, unreviewed, whatever. That costs the
  same thirty seconds a push did and still leaves a trail. The strictness lives
  at the gate into `test`, not on the way into `dev`.
- `test` and `main` are protected by rulesets — no force push, no deletion, no
  state without green required checks, `bypass_actors = 0`. `main` accepts
  **merged pull requests only**.
- `promote-to-test.yml` advances `test` once all eight required checks are green —
  **TypeScript, Java, Go, Python, C#, PHP, Dart, Rust** — and new code commits
  are covered by a passing `airforce-review` check from `airforce-review-bot` on
  their merged PR head as the normal path (trusted-bot commits and PR merge
  commits are exempt, and qualifying zero-diff sync merges can be exempt from
  missing-review coverage when no blocking verdict exists). When the gate holds,
  the run does **not** turn red: the reason is filed as a self-closing
  `dev blocked from promoting to test` issue instead.
- Settle `airforce-review-bot` findings by pushing fixes in a new commit or
  replying in the inline review thread mentioning `@airforce-review-bot` with
  concrete evidence so the bot can resolve the thread. Unresolved legacy
  high-severity findings can still block promotion even after `airforce-review`
  passes (inline replies to the current bot do not clear them); for any legacy
  blocker, follow the commit-comment remediation instructions printed in the
  `dev blocked from promoting to test` issue. Answer promptly: a failing or
  missing review blocks delivery for everyone, not just your own commit.
- **`dev` must be releasable at all times.** Unfinished work belongs on its own
  branch. Half-finished commits on `dev` block everyone else's delivery.
- **No cherry-picking between `dev` and `main`.** A release is a merge of the
  whole state. Cherry-picking puts the same work in the tree twice under two
  different SHAs; the next merge can then resolve to the older copy and silently
  revert finished work.

**Three traps, all three observed in practice:**

1. **Work through pull requests.** `airforce-review.yml` runs automatically on
   non-draft same-repository pull requests (`opened`, `ready_for_review`,
   `synchronize`). If the `airforce-review` check is missing on a ready PR, a
   repository collaborator (`OWNER`, `MEMBER`, or `COLLABORATOR`) can trigger it
   by commenting `@airforce-review-bot /review` on the PR; external fork
   contributors should ask a maintainer to request the review.
2. **A push made by a bot triggers nothing at all** — by GitHub's design, a push
   authenticated with `GITHUB_TOKEN` starts no workflows. If the newest `dev`
   commit came from the sync bot, the chain stalls until a human pushes.
3. **The default branch is `main` — for `schedule` and `workflow_run`.** Those
   two always read the workflow file from the default branch, never from the
   branch concerned. A change to a scheduled or downstream workflow that only
   exists on `dev` therefore takes effect only after a release.
   **`workflow_dispatch` behaves differently**, and that is the useful exception:
   it runs the version from the ref you name. Measured on 2026-08-25 —
   `gh workflow run … --ref dev` produced a run on the head of `dev`, not on
   `main`. A workflow only has to **exist** on the default branch to be
   dispatchable at all; one that is new and missing there is invisible.

## House rules

- **No AI attribution** in commits, pull requests, code or docs (no
  `Co-Authored-By` trailers).
- **Never `git add -A` / `git add .`.** Run `git status --short` first and stage
  explicit paths.
- **Never commit credentials** — no API keys, no tokens, not even as a plausible
  looking example value. Examples use obvious placeholders.
- **Keep the SDKs in step.** A new endpoint, a renamed field or a changed default
  is not done until every language has it and `docs/API_SURFACE.md` reflects it.
- Code, identifiers, comments and documentation are **English**.
- Dependabot targets **`dev`**, not the default branch. Without `target-branch` a
  bump would land on `main` without ever having been on `dev` — never through the
  gate, never accepted. Precisely the kind of change nobody reads by hand.
