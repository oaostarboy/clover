from pathlib import Path

from clover_cli import desktop_swap as ds


def _ctx(cfg):
    return ds.context_from_install(Path("/nonexistent"), clover_home=Path("/nonexistent/h"), config=cfg)


def test_default_is_enabled():
    assert ds.desktop_app_updates_enabled({}) is True
    assert _ctx({}).desktop_app is True


def test_false_leaves_app_alone(monkeypatch):
    ctx = _ctx({"updates": {"desktop_app": False}})
    assert ctx.desktop_app is False
    monkeypatch.setattr(ds, "git_credential_token", lambda *a, **k: (_ for _ in ()).throw(AssertionError("network")))
    r = ds.swap_desktop(ctx)
    assert r.status == "disabled"
    assert r.message == ds.MSG_DISABLED


def test_string_false_also_disables():
    assert ds.desktop_app_updates_enabled({"updates": {"desktop_app": "false"}}) is False
