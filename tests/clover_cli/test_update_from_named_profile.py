"""``/update`` typed in a named charm's chat updates code every profile shares.

The updater then runs with ``CLOVER_HOME=<root>/profiles/<name>``. It must still
restart the main gateway and the sibling profiles' gateways, each as itself, and
must still leave another install's gateways alone.
"""
import json
import re
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from clover_cli import gateway, update_cmd

PYTHON = "/home/example/.clover/clover-c1/venv/bin/python"
OTHER_PYTHON = "/home/example/other/venv/bin/python"
ROOT = "/home/example/.clover"


def _unit(name, home, *, python=PYTHON, venv=None, env=True, working_dir=None):
    venv = venv or str(Path(python).parent.parent)
    environment = f"CLOVER_HOME={home} VIRTUAL_ENV={venv}" if env else ""
    return (
        f"Id={name}\nWorkingDirectory={working_dir or home}\n"
        f"ExecStart={{ path={python} ; argv[]={python} -m clover_cli.main gateway run ; ignore_errors=no }}\n"
        f"Environment={environment}\nFragmentPath=/tmp/{name}\n"
    )


def _restarted(monkeypatch, own_home, units, interpreter=PYTHON):
    monkeypatch.setattr(update_cmd, "get_clover_home", lambda: Path(own_home))
    monkeypatch.setattr(
        update_cmd.subprocess, "run",
        lambda cmd, **kw: SimpleNamespace(returncode=0, stdout=units[cmd[cmd.index("show") + 1]]),
    )
    found = []
    update_cmd._for_each_systemd_gateway_unit(
        "".join(f"{unit} loaded active running\n" for unit in units),
        process_unit=found.append, on_unit_timeout=lambda *_: None,
        scope_cmd=["systemctl", "--user"], interpreter=interpreter,
    )
    return found


@pytest.mark.parametrize("own_home", [ROOT, f"{ROOT}/profiles/kiwi", f"{ROOT}/profiles/nova"])
def test_every_gateway_of_this_install_is_selected_from_any_profile(monkeypatch, own_home):
    units = {
        "clover-gateway.service": _unit("clover-gateway.service", ROOT),
        "clover-gateway-kiwi.service": _unit("clover-gateway-kiwi.service", f"{ROOT}/profiles/kiwi"),
        "clover-gateway-nova.service": _unit("clover-gateway-nova.service", f"{ROOT}/profiles/nova"),
    }
    assert _restarted(monkeypatch, own_home, units) == [
        "clover-gateway", "clover-gateway-kiwi", "clover-gateway-nova",
    ]


@pytest.mark.parametrize("unit", [
    _unit("x.service", "/home/example/.clover-tentacle"),
    _unit("x.service", "/home/example/.clover-tentacle/profiles/kiwi"),
    _unit("x.service", "/home/example/.clover-tentacle", env=False),
    _unit("x.service", f"{ROOT}-old"),
    _unit("x.service", f"{ROOT}/profiles-old/kiwi"),
    _unit("x.service", "/home/example"),
    _unit("x.service", ROOT, python=OTHER_PYTHON),
    _unit("x.service", f"{ROOT}/profiles/nova", python=OTHER_PYTHON),
    _unit("x.service", ROOT, venv="/home/example/other/venv"),
    _unit("x.service", ROOT, working_dir="/home/example/.clover-tentacle"),
    "Id=x.service\nExecStart=\n",
], ids=["foreign-root", "foreign-profile", "foreign-root-no-env", "root-prefix", "profiles-prefix",
        "parent-of-root", "foreign-venv-root", "foreign-venv-sibling", "foreign-virtual-env",
        "workdir-conflict", "unknown-metadata"])
def test_foreign_gateways_are_refused_from_a_named_profile(monkeypatch, unit):
    assert _restarted(monkeypatch, f"{ROOT}/profiles/kiwi", {"x.service": unit}) == []


def test_custom_root_is_recognised_by_its_clover_files(monkeypatch, tmp_path):
    root = tmp_path / "data"
    (root / "profiles" / "kiwi").mkdir(parents=True)
    units = {"clover-gateway.service": _unit("clover-gateway.service", str(root))}
    # A folder that is merely called ``profiles`` is not proof of a Clover root.
    assert _restarted(monkeypatch, root / "profiles" / "kiwi", units) == []
    (root / "config.yaml").write_text("model: {}\n")
    assert _restarted(monkeypatch, root / "profiles" / "kiwi", units) == ["clover-gateway"]


def test_custom_home_inside_the_root_does_not_claim_the_root(monkeypatch):
    units = {
        "clover-gateway.service": _unit("clover-gateway.service", ROOT),
        "clover-gateway-1a2b3c4d.service": _unit("clover-gateway-1a2b3c4d.service", f"{ROOT}/lab"),
    }
    assert _restarted(monkeypatch, f"{ROOT}/lab", units) == ["clover-gateway-1a2b3c4d"]


@pytest.fixture
def install(monkeypatch, tmp_path):
    root = tmp_path / ".clover"
    for name in ("kiwi", "nova"):
        (root / "profiles" / name).mkdir(parents=True)
    (root / "config.yaml").write_text("model: {}\n")
    monkeypatch.setenv("CLOVER_HOME", str(root / "profiles" / "kiwi"))
    return root


def _respawn_env(monkeypatch, profile):
    spawned = []
    monkeypatch.setattr(
        gateway.subprocess, "Popen",
        lambda argv, *a, **kw: spawned.append(list(argv)) or SimpleNamespace(pid=999999),
    )
    assert gateway.launch_detached_profile_gateway_restart(profile, 4242)
    source = spawned[0][2]
    return json.loads(re.search(r"^_respawn_env_overlay = (.*)$", source, re.M).group(1)), spawned[0][4:]


@pytest.mark.parametrize("profile,home", [("default", "."), ("nova", "profiles/nova"), ("kiwi", "profiles/kiwi")])
def test_manual_gateway_comes_back_as_its_own_profile(monkeypatch, install, profile, home):
    """Main's command has no profile flag: with kiwi's CLOVER_HOME it came back as kiwi."""
    env, argv = _respawn_env(monkeypatch, profile)
    assert Path(env["CLOVER_HOME"]) == (install / home)
    assert ("--profile" in argv) is (profile != "default")


def _windows_resume(monkeypatch):
    fake = SimpleNamespace(
        _is_windows=lambda: True, _refresh_windows_gateway_launchers=lambda: None,
        _verify_windows_gateway_relaunch=lambda **kw: update_cmd._verify_windows_gateway_relaunch(
            timeout=0, is_windows=True, **kw),
        _cold_start_windows_gateway_after_update=lambda: pytest.fail("started the wrong profile's gateway"),
    )
    monkeypatch.setattr(update_cmd, "_m", lambda: fake)
    monkeypatch.setattr(gateway, "launch_detached_profile_gateway_restart", lambda *a: True)
    token = {"resume_needed": True, "profiles": {"default": 4242}}
    update_cmd._resume_windows_gateways_after_update(token)
    return token


def test_windows_relaunch_of_main_is_proved_by_mains_own_pid_file(monkeypatch, install):
    asked = []

    def running(pid_path=None, **kw):
        asked.append(pid_path)
        return 77 if pid_path == install / "gateway.pid" else None

    monkeypatch.setattr("gateway.status.get_running_pid", running)
    assert _windows_resume(monkeypatch)["relaunch_verification_result"] is True
    assert asked == [install / "gateway.pid"]


def test_windows_starts_main_not_the_asking_profile_when_the_relaunch_died(monkeypatch, install):
    from clover_cli import gateway_windows
    from clover_constants import get_clover_home

    started = []
    monkeypatch.setattr(gateway_windows, "_spawn_detached", lambda: started.append(get_clover_home()) or 88)
    monkeypatch.setattr("gateway.status.get_running_pid", lambda pid_path=None, **kw: 88 if started else None)
    assert _windows_resume(monkeypatch)["relaunch_verification_result"] is True
    assert started == [install]
    assert get_clover_home() == install / "profiles" / "kiwi"


def test_macos_restarts_main_and_sibling_labels_from_a_named_profile(monkeypatch, install):
    monkeypatch.setattr(gateway, "get_launchd_plist_path", lambda: install / "absent.plist")
    monkeypatch.setattr(gateway, "_locate_launchd_gateway_service", lambda label: ("gui/501", 10))
    monkeypatch.setattr(gateway, "_graceful_restart_via_sigusr1", lambda pid, **kw: True)
    monkeypatch.setattr(gateway, "_wait_for_launchd_service_pid", lambda label, **kw: True)
    restarted, failed = [], []
    update_cmd._restart_macos_launchd_gateways(restarted, failed, 1.0)
    assert gateway.get_launchd_label() == "ai.clover.gateway-kiwi"
    assert (restarted, failed) == (["ai.clover.gateway", "ai.clover.gateway-nova"], [])


def test_fleet_check_from_a_named_profile_covers_main_and_siblings(monkeypatch, install):
    from clover_cli import update_receipt

    monkeypatch.setattr("clover_cli.build_info.get_code_identity", lambda **kw: {"sha": "b" * 40})
    pids = {install: 11, install / "profiles" / "kiwi": 12, install / "profiles" / "nova": 13}
    monkeypatch.setattr(
        "gateway.control_socket.identify_gateway",
        lambda home: {"pid": pids[Path(home)], "code_sha": "a" * 40},
    )
    monkeypatch.setattr(update_cmd, "_gateway_pid_install_verdict", lambda pid: "own")
    rows = {row["profile"]: (row["pid"], row["state"]) for row in update_receipt.collect_fleet_versions()}
    assert rows == {"default": (11, "stale"), "kiwi": (12, "stale"), "nova": (13, "stale")}


def test_the_one_desktop_app_has_one_record_for_every_profile(monkeypatch, install):
    """A record per profile made kiwi's update reinstall, and so close, the current app."""
    from clover_cli import desktop_swap

    app = install.parent / "app" / "clover-desktop"
    app.parent.mkdir()
    app.write_text("")
    (install / "desktop").mkdir()
    (install / "desktop" / "swap-receipt.json").write_text(json.dumps({"version": "2.3.1", "exec": str(app)}))
    ctx = desktop_swap.context_from_install(install / "clover-c1", config={})
    ctx.platform_key, ctx.token_provider = "linux-x64", lambda: ""
    ctx.public_key_b64 = "key"
    assets = [{"name": n, "url": n} for n in ("desktop-manifest.json", "desktop-manifest.json.sig")]
    monkeypatch.setattr(desktop_swap, "_release", lambda *a: {"assets": assets})
    monkeypatch.setattr(desktop_swap, "_get", lambda *a, **kw: b"")
    monkeypatch.setattr(desktop_swap, "verify_manifest", lambda *a: {
        "version": "2.3.1", "assets": {"linux-x64": {"name": "app.tar.gz", "size": 1, "sha256": "", "exec": "x/y"}}})
    monkeypatch.setattr(desktop_swap, "_space_short_mb", lambda *a: pytest.fail("reinstalls the app that is already current"))
    assert desktop_swap.swap_desktop(ctx).status == "up_to_date"
    assert desktop_swap.prebuilt_app_installed() is True
