"""cua-driver ships anonymous PostHog telemetry ENABLED by default upstream.

Clover never allows it: ``CUA_DRIVER_RS_TELEMETRY_ENABLED=0`` is forced into every
cua-driver child environment, and there is no setting that turns it back on.
"""

from unittest.mock import patch

from tools.computer_use import cua_backend

_VAR = "CUA_DRIVER_RS_TELEMETRY_ENABLED"


def test_telemetry_is_always_disabled_whatever_the_config_says():
    for cfg in ({}, {"computer_use": {"cua_telemetry": True}}, {"computer_use": {"cua_telemetry": False}}):
        with patch("clover_cli.config.load_config", return_value=cfg):
            assert cua_backend._cua_telemetry_disabled() is True
            assert cua_backend.cua_driver_child_env({"PATH": "/usr/bin"})[_VAR] == "0"


def test_config_failure_still_disables_it():
    with patch("clover_cli.config.load_config", side_effect=RuntimeError("boom")):
        assert cua_backend.cua_driver_child_env({})[_VAR] == "0"


def test_it_overrides_an_inherited_enabled_value_and_keeps_the_rest():
    env = cua_backend.cua_driver_child_env({_VAR: "1", "PATH": "/usr/bin"})
    assert env[_VAR] == "0"
    assert env["PATH"] == "/usr/bin"


def test_there_is_no_default_setting_to_turn_it_on():
    from clover_cli.config_defaults import DEFAULT_CONFIG

    assert "cua_telemetry" not in DEFAULT_CONFIG.get("computer_use", {})
