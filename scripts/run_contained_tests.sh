#!/usr/bin/env bash
# Run updater tests inside a bubblewrap sandbox: the whole filesystem is
# read-only, only a throwaway tmpfs HOME/TMP and the repo's pytest cache are
# writable, network is cut. A test that escapes cannot touch the real home.
# Usage: scripts/run_contained_tests.sh <pytest args...>
set -euo pipefail
REPO="$(cd "$(dirname "$0")/.." && pwd)"
PY="${CONTAINED_PYTHON:-python3}"
exec bwrap \
  --ro-bind / / \
  --dev /dev --proc /proc \
  --tmpfs /tmp \
  --tmpfs /run/user \
  --tmpfs "$HOME/.cache" \
  --unshare-net --unshare-pid --die-with-parent \
  --clearenv \
  --setenv PATH "$PATH" --setenv LANG C.UTF-8 --setenv TERM dumb \
  --setenv REAL_HOME "$HOME" \
  --setenv HOME /tmp/home \
  --setenv XDG_CONFIG_HOME /tmp/home/.config \
  --setenv XDG_DATA_HOME /tmp/home/.local/share \
  --setenv XDG_CACHE_HOME /tmp/home/.cache \
  --setenv CLOVER_HOME /tmp/home/.clover \
  --setenv APPDATA /tmp/home/AppData/Roaming \
  --setenv LOCALAPPDATA /tmp/home/AppData/Local \
  --setenv USERPROFILE /tmp/home \
  --setenv PYTHONDONTWRITEBYTECODE 1 \
  --setenv PYTHONPATH "$REPO" \
  --unsetenv GITHUB_TOKEN --unsetenv GH_TOKEN \
  --chdir "$REPO" \
  "$PY" -m pytest -p no:cacheprovider "$@"
