#!/usr/bin/env bash
# Contained end-to-end proof: chat /update with the gateway ON.
#
# Runs inside bubblewrap (real home read-only, network cut, private /tmp):
#   1. a throwaway install (git clone of this tree) with a local bare origin
#      that is one commit ahead, so the update really pulls;
#   2. a fake model server (slow streaming) + the gateway's API server, with
#      a long turn in flight when the update starts;
#   3. a fake signed desktop release (tests/e2e_desktop_release.py);
#   4. the exact command chat /update spawns: `clover update --gateway`.
# Pass = desktop app installed + confirmed, old app gone, exactly ONE gateway
# process afterwards (held 60 s), the in-flight turn finished, state running.
# Usage: scripts/e2e_chat_update_gateway_on.sh   (writes /tmp/... only)
set -euo pipefail
REPO="$(cd "$(dirname "$0")/.." && pwd)"
PY="${CONTAINED_PYTHON:-python3}"
OUT="${E2E_OUT:-$REPO/.e2e-out}"
mkdir -p "$OUT"
exec bwrap \
  --ro-bind / / \
  --dev /dev --proc /proc \
  --tmpfs /tmp --tmpfs /run/user --tmpfs "$HOME/.cache" \
  --bind "$OUT" "$OUT" \
  --unshare-net --unshare-pid --die-with-parent \
  --clearenv \
  --setenv PATH "$PATH" --setenv E2E_FROM "${E2E_FROM:-}" --setenv LANG C.UTF-8 --setenv TERM dumb \
  --setenv REAL_HOME "$HOME" \
  --setenv HOME /tmp/home \
  --setenv XDG_CONFIG_HOME /tmp/home/.config \
  --setenv XDG_DATA_HOME /tmp/home/.local/share \
  --setenv XDG_CACHE_HOME /tmp/home/.cache \
  --setenv CLOVER_HOME /tmp/home/.clover \
  --setenv PYTHONDONTWRITEBYTECODE 1 \
  --unsetenv GITHUB_TOKEN --unsetenv GH_TOKEN --unsetenv DISPLAY --unsetenv WAYLAND_DISPLAY \
  --unsetenv INVOCATION_ID \
  --chdir /tmp \
  "$PY" "$REPO/tests/e2e/chat_update_gateway_on.py" "$REPO" "$OUT"
