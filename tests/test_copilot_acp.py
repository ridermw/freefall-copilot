"""`copilot-acp:` (the Copilot CLI's ACP mode) and the `copilot:` fallback to it.

Runs tests/acp_agent_stub.py as the "copilot" CLI (a real child process
speaking ACP over stdio); never the real CLI or a model.

    copilot:  start fails with sdk | version | transport, first start only
        -> copilot-acp: (same CLI, lockdown flags, private <pid>-acp home)
    auth / lockdown failures, copilot_fallback = "off", or a later failure
        -> reported as they are
"""

from __future__ import annotations

import asyncio
import json
import stat
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from freefall.config import Config, ConfigError, load_config
from freefall.providers import acp, copilot, copilot_acp, get_provider
from freefall.providers import copilot_runtime as rt
from freefall.providers.base import Message
from freefall.types import Frame

STUB = Path(__file__).with_name("acp_agent_stub.py")
MSGS = [Message("system", "SYSTEM PROMPT"), Message("user", "Task: open a new Safari tab")]
FRAME = Frame(b"\xff\xd8jpeg", 64, 40, 0.0)
LINES = 'press cmd+t\ndone "opened a new Safari tab"\n'


@pytest.fixture
def cli(tmp_path):
    """A `copilot` executable that is the ACP stub, plus its JSONL log."""
    if sys.platform == "win32":
        pytest.skip("no Copilot CLI is trusted on Windows yet")
    exe = tmp_path / "bin" / "copilot"
    exe.parent.mkdir()
    settings = tmp_path / "stub-settings.json"
    log = tmp_path / "copilot.jsonl"
    exe.write_text(
        f"#!{sys.executable}\nimport json, os, runpy\n"
        f"os.environ.update(json.load(open({str(settings)!r}, encoding='utf-8')))\n"
        f"runpy.run_path({str(STUB)!r}, run_name='__main__')\n",
        encoding="utf-8",
    )
    exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
    settings.write_text(json.dumps({"ACP_STUB_LOG": str(log), "ACP_STUB_MODE": "lines"}), encoding="utf-8")

    def entries():
        return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []

    return SimpleNamespace(exe=str(exe), entries=entries, data=tmp_path / "data")


def run(coro):
    async def wrapped():
        try:
            return await coro
        finally:
            await acp.close_all()

    return asyncio.run(wrapped())


async def collect(p):
    return "".join([d async for d in p.stream(MSGS, images=[FRAME])])


def test_copilot_acp_runs_the_cli_locked_down_with_its_own_private_home(cli, monkeypatch):
    monkeypatch.setenv("GH_TOKEN", "x" * 20)
    cfg = Config(provider="copilot-acp:gpt-5.6-luna", copilot_bin=cli.exe, data_dir=str(cli.data))
    p = get_provider("copilot-acp:gpt-5.6-luna", cfg)
    assert isinstance(p, copilot_acp.CopilotAcpProvider) and p.name == "copilot-acp:gpt-5.6-luna"
    assert run(collect(p)) == LINES
    start = cli.entries()[0]
    assert start["argv"] == [*copilot_acp.LOCKDOWN[0:], "--model", "gpt-5.6-luna"]
    assert {"COPILOT_HOME", "COPILOT_SKIP_CLI_DOWNLOAD", "COPILOT_TELEMETRY_DISABLED"} <= set(start["env"])
    assert "GH_TOKEN" not in start["env"]
    home = p._home.path
    assert home.parent == cli.data / "copilot-home" and home.name.startswith(f"{rt.os.getpid()}-acp-")
    p._home.remove()
    assert not home.exists()


def test_auto_passes_no_model_flag():
    assert copilot_acp.argv_for("/opt/copilot", "auto") == ["/opt/copilot", *copilot_acp.LOCKDOWN]
    assert "--available-tools" in copilot_acp.LOCKDOWN and "--disable-builtin-mcps" in copilot_acp.LOCKDOWN


def test_no_trusted_cli_means_an_install_hint(tmp_path):
    p = copilot_acp.CopilotAcpProvider("auto", config=Config(data_dir=str(tmp_path)), path=None)
    with pytest.raises(Exception, match="copilot login"):
        run(collect(p))


def broken_sdk(path, env, home):
    raise ImportError("no module named copilot", name="copilot")


def _provider(cli, factory, **cfg):
    config = Config(provider="copilot:auto", copilot_bin=cli.exe, data_dir=str(cli.data), **cfg)
    return copilot.CopilotProvider("auto", config=config, client_factory=factory, cli_path=cli.exe)


def test_a_broken_sdk_falls_back_to_acp_once_and_says_so(cli, capsys):
    p = _provider(cli, broken_sdk)
    assert run(collect(p)) == LINES
    assert p.name == "copilot:auto (via ACP)" and "SDK is not available" in p.fallback_reason
    assert "using the Copilot CLI's ACP mode" in capsys.readouterr().err
    assert run(collect(p)) == LINES  # stays on ACP; the SDK is not retried mid-session
    assert not list((cli.data / "copilot-home").glob(f"{rt.os.getpid()}-sdk-*"))  # the SDK home was not left behind


def test_fallback_off_reports_the_sdk_failure(cli):
    p = _provider(cli, broken_sdk, copilot_fallback="off")
    with pytest.raises(rt.CopilotError) as e:
        run(collect(p))
    assert e.value.kind == "sdk" and p._acp is None


def test_sign_in_problems_never_fall_back(cli):
    def signed_out(path, env, home):
        class C:
            async def start(self):
                pass

            async def get_status(self):
                return SimpleNamespace(version="1.0.128", protocol_version=4)

            async def get_auth_status(self):
                return SimpleNamespace(is_authenticated=True, auth_type="gh-cli", login="octo")

            async def stop(self):
                pass

        return C()

    p = _provider(cli, signed_out)
    with pytest.raises(rt.CopilotError) as e:
        run(collect(p))
    assert e.value.kind == "auth" and p._acp is None and not cli.entries()


def test_a_failure_after_a_good_start_is_reported_not_rerouted(cli):
    from test_copilot_provider import FakeClient

    async def go():
        p = _provider(cli, lambda path, env, home: FakeClient(path, env, home))
        assert "press cmd+t" in await collect(p)  # a good start
        p._rt.closed = True  # then the CLI dies
        p._factory = broken_sdk  # and cannot be started again
        with pytest.raises(rt.CopilotError) as e:
            await collect(p)
        assert e.value.kind == "sdk" and p._acp is None and not cli.entries()
        await rt.close_all()

    run(go())


def test_copilot_fallback_accepts_only_acp_or_off(tmp_path, monkeypatch):
    import freefall.config as config

    monkeypatch.setattr(config, "CONFIG_PATHS", [tmp_path / "none.toml"])
    monkeypatch.setenv("FREEFALL_COPILOT_FALLBACK", "OFF")
    assert load_config().copilot_fallback == "off"
    monkeypatch.setenv("FREEFALL_COPILOT_FALLBACK", "sometimes")
    with pytest.raises(ConfigError, match="copilot_fallback must be acp or off"):
        load_config()
