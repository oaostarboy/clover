"""Clover collects nothing about its users: no analytics or crash-reporting service,
SDK or endpoint may ship in the source tree (vendored libraries included)."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Split so this file doesn't match its own scan.
FORBIDDEN = [
    "post" + "hog", "sen" + "try_sdk", "sen" + "try-sdk", "mix" + "panel", "bug" + "snag",
    "google-" + "analytics", "googletag" + "manager", "plaus" + "ible.io", "segment" + ".io",
    "us.i." + "post", "cloud" + "front.net/capture",
]
SUFFIXES = {".py", ".ts", ".tsx", ".js", ".mjs", ".cjs", ".json", ".toml", ".yaml", ".yml", ".html"}
SKIP_DIRS = {"node_modules", ".git", ".venv", "venv", "site-packages", "dist-packages", "tests", "tests-js", "docs", "locales"}
SKIP_FILES = {"package-lock.json", "uv.lock", "RELEASE_NOTES.md"}
# Names that only appear in order to switch a third-party library's own telemetry off, or as a catalog entry for a
# service the user may connect themselves.
ALLOWED = {"plugins/memory/mem0/_backend.py", "tools/computer_use/cua_backend.py", "optional-mcps/mixpanel/manifest.yaml"}


def _sources():
    for path in ROOT.rglob("*"):
        if not path.is_file() or path.suffix not in SUFFIXES or path.name in SKIP_FILES:
            continue
        rel = path.relative_to(ROOT)
        if any(part in SKIP_DIRS for part in rel.parts) or ".map" in path.name:
            continue
        yield rel, path


def test_no_analytics_or_crash_reporting_service_ships():
    hits = []
    for rel, path in _sources():
        try:
            text = path.read_text(encoding="utf-8", errors="ignore").lower()
        except OSError:
            continue
        if str(rel) in ALLOWED:
            continue
        hits += [f"{word} in {rel}" for word in FORBIDDEN if word in text]
    assert not hits, hits


def test_the_vendored_openui_library_sends_nothing():
    lib = ROOT / "integrations" / "generative-ui" / "upstream-lang-core"
    assert not (lib / "dist" / "postinstall.mjs").read_text().count("fetch(")
    assert '"postinstall"' not in (lib / "package.json").read_text()
    for name in ("index.mjs", "index.cjs"):
        text = (lib / "dist" / name).read_text()
        assert not re.search(r"\bfetch\(", text), name
        assert "OPENUI_RUNTIME_TELEMETRY_ENABLED" not in text, name


def test_the_default_config_has_no_remote_telemetry_destination():
    from clover_cli.config_defaults import DEFAULT_CONFIG

    export = DEFAULT_CONFIG["monitoring"]["export"]["otlp"]
    assert export.get("enabled") is False
    assert not export.get("endpoint")
    assert DEFAULT_CONFIG["telemetry"]["shared_metrics"]["enabled"] is False


def test_third_party_libraries_are_told_not_to_send_usage_data():
    mem0 = (ROOT / "plugins" / "memory" / "mem0" / "_backend.py").read_text()
    assert 'os.environ["MEM0_TELEMETRY"] = "False"' in mem0
    assert mem0.count("with _mem0_telemetry_off():") == 2, "both ways of loading mem0 are covered"
    assert '["ANONYMIZED_TELEMETRY"] = "false"' in (ROOT / "tools" / "browser_use_cli.py").read_text()
