"""Asking "is speech available?" never installs a package and never uses the network.

The tool list of every first message asks it. It used to run pip for the default voice
(edge), so a person without internet waited about 14 seconds for the first reply.
"""
import json
import queue
import socket
import subprocess
import sys
import threading
import types

import pytest

from tools import lazy_deps, tts_tool

SDKS = {
    "edge": ("tts.edge", "edge_tts"),
    "elevenlabs": ("tts.elevenlabs", "elevenlabs"),
    "mistral": ("tts.mistral", "mistralai"),
}


@pytest.fixture
def box(monkeypatch):
    """No speech package here; installs are allowed; pip and the network are recorded."""
    calls = []
    monkeypatch.delenv("CLOVER_DISABLE_LAZY_INSTALLS", raising=False)
    monkeypatch.setenv("ELEVENLABS_API_KEY", "k")
    monkeypatch.setenv("MISTRAL_API_KEY", "k")
    for name in ("edge_tts", "elevenlabs", "elevenlabs.client", "mistralai", "mistralai.client", "neutts"):
        monkeypatch.setitem(sys.modules, name, None)
    real = lazy_deps._is_satisfied
    ours = {spec for feature, _ in SDKS.values() for spec in lazy_deps.LAZY_DEPS[feature]}
    monkeypatch.setattr(lazy_deps, "_is_satisfied", lambda spec: False if spec in ours else real(spec))

    def pip(specs, **kwargs):
        calls.append(("pip", tuple(specs)))
        return lazy_deps._InstallResult(False, "", "no internet")

    monkeypatch.setattr(lazy_deps, "_venv_pip_install", pip)
    monkeypatch.setattr(socket.socket, "connect", lambda *a: calls.append(("connect", a[1:])))
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: calls.append(("dns", a)) or [])
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: calls.append(("run", a)))
    return calls


def _choose(monkeypatch, provider):
    monkeypatch.setattr(tts_tool, "_load_tts_config", lambda: {"provider": provider})


@pytest.mark.parametrize("provider", SDKS)
def test_the_check_installs_nothing_and_speech_counts_as_available(box, monkeypatch, provider):
    _choose(monkeypatch, provider)
    assert tts_tool.check_tts_requirements() is True
    assert box == []


@pytest.mark.parametrize("provider", sorted(tts_tool.BUILTIN_TTS_PROVIDERS))
def test_no_built_in_voice_installs_from_the_check(box, monkeypatch, provider):
    _choose(monkeypatch, provider)
    tts_tool.check_tts_requirements()
    assert [c for c in box if c[0] == "pip"] == []


@pytest.mark.parametrize("provider", SDKS)
def test_not_installed_and_not_allowed_to_install_is_not_available(box, monkeypatch, provider):
    _choose(monkeypatch, provider)
    monkeypatch.setattr(lazy_deps, "_allow_lazy_installs", lambda: False)
    assert tts_tool.check_tts_requirements() is False
    assert box == []


@pytest.mark.parametrize("provider", SDKS)
def test_installed_is_available_even_without_installs(box, monkeypatch, provider):
    _choose(monkeypatch, provider)
    monkeypatch.setitem(sys.modules, SDKS[provider][1], types.ModuleType(SDKS[provider][1]))
    monkeypatch.setattr(lazy_deps, "_allow_lazy_installs", lambda: False)
    assert tts_tool.check_tts_requirements() is True
    assert box == []


def test_a_managed_install_that_cannot_add_packages_is_not_available(box, monkeypatch):
    _choose(monkeypatch, "edge")
    monkeypatch.setattr("clover_cli.config.get_managed_system", lambda: "NixOS")
    assert tts_tool.check_tts_requirements() is False
    assert box == []


@pytest.mark.parametrize("provider", ["elevenlabs", "mistral"])
def test_no_key_is_not_available(box, monkeypatch, provider):
    _choose(monkeypatch, provider)
    monkeypatch.setattr(tts_tool, "_resolve_provider_key", lambda *a: "")
    assert tts_tool.check_tts_requirements() is False


@pytest.mark.parametrize("provider", SDKS)
def test_real_speech_still_installs(box, monkeypatch, tmp_path, provider):
    _choose(monkeypatch, provider)
    said = json.loads(tts_tool.text_to_speech_tool("hello", output_path=str(tmp_path / "a.mp3")))
    assert said["success"] is False
    assert ("pip", lazy_deps.LAZY_DEPS[SDKS[provider][0]]) in box


def test_live_speech_installs_once_and_the_words_still_show(box, monkeypatch):
    """No internet: one try, not one for each sentence, and the text is still shown."""
    _choose(monkeypatch, "edge")
    text, done, shown = queue.Queue(), threading.Event(), []
    for part in ("This is the first long sentence. ", "This is the second long sentence. ", None):
        text.put(part)
    tts_tool.stream_tts_to_speaker(text, threading.Event(), done, display_callback=shown.append)
    assert done.is_set()
    assert len([c for c in box if c[0] == "pip"]) == 1
    assert "".join(shown).split() == "This is the first long sentence. This is the second long sentence.".split()


def test_the_picture_check_installs_nothing_and_real_use_does(box, monkeypatch):
    """The same fault for a person with a FAL key: the picture tool's check ran pip."""
    from tools import image_generation_tool as pictures

    monkeypatch.setattr(pictures, "fal_client", None)
    monkeypatch.setattr(pictures, "check_fal_api_key", lambda: True)
    monkeypatch.setattr(pictures, "_read_configured_image_provider", lambda: None)
    monkeypatch.setitem(sys.modules, "fal_client", None)
    real = lazy_deps._is_satisfied
    monkeypatch.setattr(
        lazy_deps, "_is_satisfied",
        lambda spec: False if spec in lazy_deps.LAZY_DEPS["image.fal"] else real(spec),
    )
    assert pictures.check_image_generation_requirements() is True
    assert box == []
    with pytest.raises(ImportError):
        pictures._submit_fal_request("m", {})
    assert ("pip", lazy_deps.LAZY_DEPS["image.fal"]) in box
    monkeypatch.setattr(lazy_deps, "_allow_lazy_installs", lambda: False)
    assert pictures.check_image_generation_requirements() is False
