"""`clover setup` offers to install the desktop app itself (no separate command)."""

from clover_cli import setup as s


def test_offer_installs_on_yes(monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(s, "_desktop_offer_possible", lambda: True)
    monkeypatch.setattr(s, "prompt_yes_no", lambda q, default=True: True)
    monkeypatch.setattr(s, "_install_desktop_app", lambda: calls.append(1) or "The new Clover desktop app is installed and open.")
    s._offer_desktop_app()
    assert calls == [1]
    assert "installed and open" in capsys.readouterr().out


def test_offer_skips_on_no(monkeypatch):
    calls = []
    monkeypatch.setattr(s, "_desktop_offer_possible", lambda: True)
    monkeypatch.setattr(s, "prompt_yes_no", lambda q, default=True: False)
    monkeypatch.setattr(s, "_install_desktop_app", lambda: calls.append(1) or "")
    s._offer_desktop_app()
    assert calls == []


def test_offer_silent_when_not_possible(monkeypatch):
    asked = []
    monkeypatch.setattr(s, "_desktop_offer_possible", lambda: False)
    monkeypatch.setattr(s, "prompt_yes_no", lambda q, default=True: asked.append(1) or True)
    s._offer_desktop_app()
    assert asked == []


def test_offer_never_raises_on_install_error(monkeypatch, capsys):
    monkeypatch.setattr(s, "_desktop_offer_possible", lambda: True)
    monkeypatch.setattr(s, "prompt_yes_no", lambda q, default=True: True)
    def boom():
        raise RuntimeError("x")
    monkeypatch.setattr(s, "_install_desktop_app", boom)
    s._offer_desktop_app()
    assert "clover desktop --install" in capsys.readouterr().out
