"""Fork defaults: Copilot plans, decisions stay offline, voice stays local;
anything the user sets still wins. And `freefall doctor` says how Copilot is."""

from __future__ import annotations

import pytest

import freefall.config as config
from freefall.cli import copilot_plan_check, doctor_fixes
from freefall.config import Config
from freefall.providers import copilot_runtime as rt


@pytest.fixture
def no_files(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CONFIG_PATHS", [tmp_path / "none.toml"])
    for name in ("FREEFALL_PROVIDER", "FREEFALL_DECIDER", "FREEFALL_STT"):
        monkeypatch.delenv(name, raising=False)
    return tmp_path


def test_load_config_starts_from_the_fork_defaults(no_files):
    cfg = config.load_config()
    assert (cfg.provider, cfg.decider, cfg.stt) == ("copilot:", "local", "parakeet:v3")
    assert Config().provider == "openrouter:google/gemini-3.1-flash-lite"  # Config() keeps upstream's


def test_a_file_the_environment_and_options_still_win(no_files, monkeypatch):
    path = no_files / "c.toml"
    path.write_text('provider = "openrouter:x/y"\n', encoding="utf-8")
    monkeypatch.setattr(config, "CONFIG_PATHS", [path])
    assert config.load_config().provider == "openrouter:x/y"
    monkeypatch.setenv("FREEFALL_DECIDER", "openai:gpt-6-luna")
    assert config.load_config().decider == "openai:gpt-6-luna"
    assert config.load_config(overrides={"stt": "whisper-local"}).stt == "whisper-local"


def test_doctor_reports_a_signed_in_copilot():
    cfg = Config(provider="copilot:")
    line, fix = copilot_plan_check(cfg, find=lambda c: "/opt/copilot", probe=lambda c, cli: ("1.0.128-2", "octo"))
    assert line == "GitHub Copilot CLI 1.0.128-2 at /opt/copilot, signed in as octo; selected" and fix is None


def test_doctor_says_how_to_fix_a_signed_out_copilot_when_it_is_selected():
    def signed_out(cfg, cli):
        raise rt.CopilotError("auth", "GitHub Copilot is not signed in.", rt.SIGN_IN_HINT)

    line, fix = copilot_plan_check(Config(provider="copilot:"), find=lambda c: "/opt/copilot", probe=signed_out)
    assert "auth problem; selected" in line and "copilot login" in fix
    line, fix = copilot_plan_check(Config(provider="fake:demo"), find=lambda c: "/opt/copilot", probe=signed_out)
    assert fix is None  # not selected: nothing to fix


def test_a_file_error_in_the_copilot_probe_does_not_stop_doctor():
    def no_home(cfg, cli):
        raise PermissionError(13, "Permission denied", "/private/home")

    line, fix = copilot_plan_check(Config(provider="copilot:"), find=lambda c: "/opt/copilot", probe=no_home)
    assert "could not start (PermissionError); selected" in line and "writable" in fix
    assert "/private/home" not in line + fix  # the type only, never the message
    line, fix = copilot_plan_check(Config(provider="fake:demo"), find=lambda c: "/opt/copilot", probe=no_home)
    assert fix is None


def test_doctor_without_a_copilot_cli(monkeypatch):
    monkeypatch.setattr("freefall.cli.chatgpt_ownership_issue", lambda: None)
    line, fix = copilot_plan_check(Config(provider="copilot:"), find=lambda c: None)
    assert "not found" in line and "copilot login" in fix


def test_no_model_reachable_suggests_copilot_first(monkeypatch):
    import freefall.cli as cli

    monkeypatch.setattr(cli.sys, "platform", "darwin")  # Windows has its own, shorter line
    fixes = doctor_fixes([], set(), set(), Config(provider="openrouter:x/y", decider="local"), (None, None))
    assert any("run copilot login, then --provider copilot:" in f for f in fixes)


def test_copilot_grounding_uses_the_models_own_coordinate_space(no_files):
    from freefall.commands import NORM1000, PIXELS, coordinate_space
    from freefall.live.resolve import ProviderGrounder

    assert config.load_config().grounder == "copilot:claude-haiku-5.5"
    g = ProviderGrounder("copilot:claude-haiku-5.5", Config())
    assert coordinate_space(g.provider) == PIXELS
    assert coordinate_space(ProviderGrounder("copilot:gemini-4-hydrogen", Config()).provider) == NORM1000
    assert coordinate_space(ProviderGrounder("copilot:", Config()).provider) == PIXELS
