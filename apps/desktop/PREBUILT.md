# This folder is for development only

Clover users no longer build the desktop app on their own computer.
`clover update`, chat `/update` and the installers download the prebuilt,
signed Clover desktop app instead (see `clover_cli/desktop_swap.py`).

`clover desktop --source` / `--force-build` still build this folder for
development.

This file also changes the desktop content hash, so an older updater that is
running the first half of an update hands the desktop step to the new code
(`clover desktop --build-only`, which installs the prebuilt app) instead of
reporting the old build as up to date.
