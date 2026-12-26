#!/usr/bin/env bash
# Verify pinned gitleaks binary (copied before verification) and scan new commits.
set -euo pipefail

CACHE_BIN="$HOME/.cache/gitleaks/gitleaks"
BIN="${RUNNER_TEMP:?}/gitleaks"

install_gitleaks() {
  if [ -x "$CACHE_BIN" ]; then
    cp "$CACHE_BIN" "$BIN"
    if printf '%s  %s\n' "$GITLEAKS_BIN_SHA256" "$BIN" | sha256sum -c --status -; then
      chmod +x "$BIN"
      return 0
    fi
    rm -f "$BIN" "$CACHE_BIN"
  fi
  local tarball="gitleaks_${GITLEAKS_VERSION}_linux_x64.tar.gz"
  curl -fsSL --retry 5 --retry-delay 10 --retry-all-errors -o "$RUNNER_TEMP/$tarball" \
    "https://github.com/gitleaks/gitleaks/releases/download/v${GITLEAKS_VERSION}/$tarball"
  printf '%s  %s/%s\n' "$GITLEAKS_SHA256" "$RUNNER_TEMP" "$tarball" | sha256sum -c -
  tar -xzf "$RUNNER_TEMP/$tarball" -C "$RUNNER_TEMP" gitleaks
  printf '%s  %s\n' "$GITLEAKS_BIN_SHA256" "$BIN" | sha256sum -c --status -
  chmod +x "$BIN"
  mkdir -p "$(dirname "$CACHE_BIN")"
  cp "$BIN" "$CACHE_BIN"
}

install_gitleaks

if [ "$EVENT_NAME" = "pull_request" ]; then
  range="$PR_BASE..$PR_HEAD"
elif [ -n "${PUSH_BEFORE:-}" ] \
  && [ "$PUSH_BEFORE" != "0000000000000000000000000000000000000000" ] \
  && git cat-file -e "${PUSH_BEFORE}^{commit}" 2>/dev/null; then
  range="$PUSH_BEFORE..$PUSH_AFTER"
else
  range="$PUSH_AFTER"
fi

count=$(git rev-list --count "$range")
echo "commits scanned: $count"

cfg_args=()
if [ -f .gitleaks.toml ]; then
  cfg_args=(--config .gitleaks.toml)
fi

"$BIN" git . --log-opts="--diff-merges=first-parent $range" "${cfg_args[@]}" --redact=100 --no-banner
