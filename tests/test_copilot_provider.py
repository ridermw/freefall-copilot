"""`copilot:` provider and its shared runtime (copilot_runtime.py).

Never runs the real Copilot CLI or a model: a fake SDK client records what
Freefall asks for and plays back session events.

    FakeClient.create_session(**opts) -> FakeSession
    FakeSession.send(text, attachments) -> plays `script` events to on() handlers
    FakeSession.rpc.{tools,skills,mcp} -> what the self-check reads
"""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from freefall.config import Config
from freefall.providers import chatgpt, copilot, copilot_runtime as rt, get_provider
from freefall.providers.base import Delta, Message, ProviderError
from freefall.types import Frame, ToolSpec

MSGS = [Message("system", "SYSTEM PROMPT"), Message("user", "Task: open a new Safari tab")]
FRAME = Frame(b"\xff\xd8jpeg", 64, 40, 0.0)
posix_only = pytest.mark.skipif(sys.platform == "win32", reason="no Copilot CLI is trusted on Windows yet")


def ev(kind: str, agent_id=None, **data):
    return SimpleNamespace(type=SimpleNamespace(value=kind), agent_id=agent_id, data=SimpleNamespace(**data))


REPLY = [
    ev("assistant.message_delta", delta_content="press cmd+t\n"),
    ev("assistant.message_delta", delta_content='type "news"\n'),
    ev("assistant.message", content='press cmd+t\ntype "news"\n'),
    ev("assistant.usage", input_tokens=1300, output_tokens=12),
    ev("session.idle"),
]


class FakeSession:
    def __init__(self, client, opts):
        self.client, self.opts = client, opts
        self.session_id = f"s{len(client.sessions)}"
        self.handlers = []
        self.sent = []
        self.aborted = self.disconnected = False
        tools = (
            client.reported_tools
            if client.reported_tools is not None
            else [SimpleNamespace(name=t.name) for t in opts["tools"]["definitions"]]
        )

        async def meta():
            return SimpleNamespace() if tools == "missing" else SimpleNamespace(tools=tools)

        async def skills():
            return SimpleNamespace(skills=client.reported_skills)

        async def mcp():
            return SimpleNamespace(servers=client.reported_servers)

        async def metrics():
            return SimpleNamespace(total_premium_request_cost=client.premium)

        self.rpc = SimpleNamespace(
            usage=SimpleNamespace(get_metrics=metrics),
            tools=SimpleNamespace(get_current_metadata=meta),
            skills=SimpleNamespace(list=skills),
            mcp=SimpleNamespace(list=mcp),
        )

    def on(self, handler):
        self.handlers.append(handler)

    async def send(self, text, attachments=None):
        self.sent.append((text, attachments))
        if self.client.send_error:
            raise self.client.send_error
        if self.client.send_hangs:
            await asyncio.sleep(3600)

        async def play():
            for e in self.client.script:
                if e == "hang":
                    await asyncio.sleep(3600)
                for h in self.handlers:
                    h(e)
                await asyncio.sleep(0)

        self.client.tasks.append(asyncio.ensure_future(play()))
        return "m1"

    async def abort(self):
        self.aborted = True

    async def disconnect(self):
        self.disconnected = True


class FakeClient:
    def __init__(self, path, env, home, **over):
        self.path, self.env, self.home = path, env, home
        self.sessions: list[FakeSession] = []
        self.deleted: list[str] = []
        self.tasks: list[asyncio.Future] = []
        self.started = self.stopped = False
        self.version, self.protocol = "1.0.128-2", 4
        self.auth = SimpleNamespace(is_authenticated=True, auth_type="user", login="octo")
        self.script = list(REPLY)
        self.send_error = None
        self.premium = 1.0
        self.send_hangs = False
        self.reported_tools = None
        self.reported_skills: list = []
        self.reported_servers: list = []
        self.__dict__.update(over)

    async def start(self):
        self.started = True

    async def get_status(self):
        return SimpleNamespace(version=self.version, protocol_version=self.protocol)

    async def get_auth_status(self):
        return self.auth

    async def create_session(self, **opts):
        s = FakeSession(self, opts)
        self.sessions.append(s)
        return s

    async def delete_session(self, sid):
        self.deleted.append(sid)

    async def stop(self):
        self.stopped = True
        for t in self.tasks:
            t.cancel()


@pytest.fixture
def made(tmp_path):
    """A client factory that remembers the clients it made."""
    clients: list[FakeClient] = []

    def factory(**over):
        def make(path, env, home):
            c = FakeClient(path, env, home, **over)
            clients.append(c)
            return c

        return make

    factory.clients = clients
    return factory


def provider(tmp_path, factory, model="gpt-5.6-luna"):
    cfg = Config(provider=f"copilot:{model}", data_dir=str(tmp_path / "data"))
    return copilot.CopilotProvider(model, config=cfg, client_factory=factory, cli_path="/opt/copilot")


async def collect(p, images=(FRAME,)):
    return [d async for d in p.stream(MSGS, images=images)]


# ------------------------------------------------------------------ the planner turn
def test_a_turn_streams_lines_from_a_locked_down_session_and_deletes_it(tmp_path, made):
    async def run():
        p = provider(tmp_path, made())
        out = await collect(p)
        c = made.clients[0]
        s = c.sessions[0]
        assert "".join(out) == 'press cmd+t\ntype "news"\n'
        assert [(d.offset, d.attempt) for d in out] == [(0, 0), (12, 0)] and all(isinstance(d, Delta) for d in out)
        # 11A: Freefall's prompt replaces Copilot's agent prompt, exactly.
        assert s.opts["system_message"] == {"mode": "replace", "content": "SYSTEM PROMPT"}
        assert s.opts["tools"] == {"definitions": [], "available_tools": []}
        assert s.opts["state"] == {"infinite_sessions": {"enabled": False}, "memory": {"enabled": False}}
        assert s.opts["hooks"]["enable_repository_hooks"] is False and s.opts["hooks"]["enable_host_hooks"] is False
        assert s.opts["skills"] == {"enabled": False} and s.opts["extensions"] == {"enabled": False}
        assert s.opts["instructions"] == {"skip_custom_instructions": True}
        assert s.opts["mcp"] == {"servers": {}, "enable_apps": False} and s.opts["github"]["telemetry_enabled"] is False
        assert s.opts["git"] == {"enable_host_git_operations": False, "coauthor_enabled": False}
        assert s.opts["model"] == "gpt-5.6-luna" and s.opts["events"] == {"streaming": True}
        text, att = s.sent[0]
        assert text == "Task: open a new Safari tab"
        assert att == [{"type": "blob", "data": FRAME.b64(), "mimeType": "image/jpeg"}]
        assert s.disconnected and c.deleted == [s.session_id]  # the record holds screenshots
        assert p.timing.input_tokens == 1300 and p.timing.first_token_at is not None
        assert p.timing.premium_requests == 1.0  # logged with the turn (turn_done)
        assert not c.stopped  # the CLI stays warm between turns
        await rt.close_all()
        assert c.stopped and not Path(c.home).exists()

    asyncio.run(run())


def test_every_permission_request_is_denied_and_only_freefall_tools_pass_the_hook(tmp_path, made):
    async def run():
        p = provider(tmp_path, made())
        await collect(p)
        opts = made.clients[0].sessions[0].opts
        decision = opts["permissions"]["on_request"](SimpleNamespace(kind="shell"), {})
        assert type(decision).__name__ == "PermissionDecisionReject"
        hook = opts["hooks"]["handlers"]["on_pre_tool_use"]
        assert (await hook({"toolName": "bash"}, {}))["permissionDecision"] == "deny"
        await rt.close_all()

    asyncio.run(run())


def test_a_whole_reply_without_deltas_still_arrives_once(tmp_path, made):
    async def run():
        p = provider(tmp_path, made(script=[ev("assistant.message", content="done\n"), ev("session.idle")]))
        assert await collect(p) == ["done\n"]
        await rt.close_all()

    asyncio.run(run())


def test_sub_agent_text_is_never_planner_output(tmp_path, made):
    async def run():
        script = [ev("assistant.message_delta", agent_id="sub", delta_content="press delete\n"), *REPLY]
        p = provider(tmp_path, made(script=script))
        assert "press delete" not in "".join(await collect(p))
        await rt.close_all()

    asyncio.run(run())


def test_a_session_error_is_classified_with_a_hint(tmp_path, made):
    async def run():
        script = [ev("session.error", error_type="error", error_code="quota_exceeded", message="premium requests used")]
        p = provider(tmp_path, made(script=script))
        with pytest.raises(rt.CopilotError) as e:
            await collect(p)
        assert e.value.kind == "quota" and "premium requests" in str(e.value)
        assert made.clients[0].deleted  # still cleaned up
        await rt.close_all()

    asyncio.run(run())


def test_a_stopped_turn_aborts_copilot_and_deletes_the_session(tmp_path, made):
    async def run():
        p = provider(tmp_path, made(script=[REPLY[0], "hang"]))
        gen = p.stream(MSGS, images=[FRAME])
        assert await gen.__anext__() == "press cmd+t\n"
        await gen.aclose()  # Esc twice / a new utterance
        s = made.clients[0].sessions[0]
        assert s.aborted and made.clients[0].deleted == [s.session_id]
        assert p.timing.premium_requests == 1.0  # a stopped turn still logs what it cost
        await rt.close_all()

    asyncio.run(run())


def test_a_dead_cli_is_restarted_on_the_next_turn(tmp_path, made):
    async def run():
        p = provider(tmp_path, made(send_error=ConnectionResetError("connection reset by peer")))
        with pytest.raises(rt.CopilotError) as e:
            await collect(p)
        assert e.value.kind == "transport" and made.clients[0].stopped
        p._factory = made()
        assert "".join(await collect(p)).startswith("press")
        assert len(made.clients) == 2
        await rt.close_all()

    asyncio.run(run())


def test_a_slow_turn_times_out_as_transport(tmp_path, made):
    async def run():
        p = provider(tmp_path, made(script=["hang"]))
        p.turn_timeout_s = 0.05
        with pytest.raises(rt.CopilotError, match="longer than"):
            await collect(p)
        assert made.clients[0].sessions[0].aborted
        assert made.clients[0].stopped  # a CLI that went quiet is restarted next time
        p.turn_timeout_s = 5
        p._factory = made()
        assert "press" in "".join(await collect(p))
        await rt.close_all()

    asyncio.run(run())


# ------------------------------------------------------------------ start-up checks (2A, 3A, 17A)
@pytest.mark.parametrize(
    "auth, needle",
    [
        (SimpleNamespace(is_authenticated=False, auth_type=None, login=None), "not signed in"),
        (SimpleNamespace(is_authenticated=True, auth_type="gh-cli", login="octo"), "gh-cli"),
        (SimpleNamespace(is_authenticated=True, auth_type="env", login="octo"), "env"),
    ],
)
def test_only_the_users_own_copilot_login_is_accepted(tmp_path, made, auth, needle):
    async def run():
        p = provider(tmp_path, made(auth=auth))
        with pytest.raises(rt.CopilotError) as e:
            await collect(p)
        assert e.value.kind == "auth" and needle in str(e.value) and "copilot login" in str(e.value)
        c = made.clients[0]
        assert c.stopped and not c.sessions and not Path(c.home).exists()

    asyncio.run(run())


@pytest.mark.parametrize("version, protocol", [("1.0.126", 4), ("1.0.128-2", 3), ("weird", 4), (None, None)])
def test_a_cli_outside_the_supported_range_asks_for_an_update(tmp_path, made, version, protocol):
    async def run():
        p = provider(tmp_path, made(version=version, protocol=protocol))
        with pytest.raises(rt.CopilotError) as e:
            await collect(p)
        assert e.value.kind == "version" and "1.0.127" in str(e.value)

    asyncio.run(run())


@pytest.mark.parametrize(
    "over",
    [
        {"reported_tools": [SimpleNamespace(name="bash")]},
        {"reported_skills": [SimpleNamespace(name="release-notes")]},
        {"reported_servers": [SimpleNamespace(name="github")]},
        {"reported_tools": "missing"},  # an answer without a tools list fails closed
        {"reported_servers": None},  # a null list too
    ],
)
def test_a_session_that_is_not_locked_down_never_gets_the_screen(tmp_path, made, over):
    async def run():
        p = provider(tmp_path, made(**over))
        with pytest.raises(rt.CopilotError) as e:
            await collect(p)
        s = made.clients[0].sessions[0]
        assert e.value.kind == "lockdown" and not s.sent and made.clients[0].deleted == [s.session_id]
        await rt.close_all()

    asyncio.run(run())


# ------------------------------------------------------------------ shared runtime (1A, 18A)
def test_consumers_share_one_runtime_until_close_all(tmp_path, made):
    async def run():
        cfg = Config(data_dir=str(tmp_path / "data"))
        factory = made()
        a = await rt.acquire(cfg, client_factory=factory, path="/opt/copilot")
        b = await rt.acquire(cfg, client_factory=factory, path="/opt/copilot")
        assert a is b and len(made.clients) == 1
        home = Path(a.home.path)
        assert home.parent == tmp_path / "data" / "copilot-home"
        if os.name != "nt":  # Windows has no POSIX mode bits
            assert oct(home.stat().st_mode & 0o777) == "0o700"
        # Providers made and dropped (warm-up, one per task) hold nothing open.
        p = copilot.CopilotProvider("auto", config=cfg, client_factory=factory, cli_path="/opt/copilot")
        await p.warm()
        await p.close()
        assert not made.clients[0].stopped and home.exists() and len(made.clients) == 1
        await rt.close_all()
        assert made.clients[0].stopped and not home.exists()
        assert (await rt.acquire(cfg, client_factory=factory, path="/opt/copilot")) is not a  # replaced
        await rt.close_all()

    asyncio.run(run())


def test_a_stalled_session_end_stops_the_runtime_instead_of_blocking(tmp_path, made, monkeypatch):
    monkeypatch.setattr(rt, "END_TIMEOUT_S", 0.05)

    async def run():
        p = provider(tmp_path, made())
        await p.warm()
        c = made.clients[0]
        forced = []

        async def stall(*a):
            await asyncio.sleep(3600)

        async def force_stop():
            forced.append(True)

        c.delete_session = stall
        c.stop = stall
        c.force_stop = force_stop
        async with asyncio.timeout(2):  # the turn and its teardown finish promptly
            assert "press" in "".join(await collect(p))
        assert forced and not Path(c.home).exists()
        await rt.close_all()

    asyncio.run(run())


def test_the_real_client_keeps_the_keychain_for_copilot_login(tmp_path):
    """SDK mode "empty" sets COPILOT_DISABLE_KEYTAR=1 and hides `copilot login`."""
    pytest.importorskip("copilot")
    client = rt._default_client_factory("/opt/copilot", {"PATH": "/usr/bin"}, str(tmp_path))
    assert client._options.mode == "coding-agent"


def test_a_send_that_is_never_acknowledged_times_out(tmp_path, made):
    async def run():
        p = provider(tmp_path, made(send_hangs=True))
        p.turn_timeout_s = 0.05
        async with asyncio.timeout(2):
            with pytest.raises(rt.CopilotError, match="longer than"):
                await collect(p)
        assert made.clients[0].stopped  # restarted on the next request
        await rt.close_all()

    asyncio.run(run())


def test_a_cancel_during_cleanup_still_deletes_the_record(tmp_path, made):
    async def run():
        runtime = await rt.acquire(Config(data_dir=str(tmp_path / "data")), client_factory=made(), path="/opt/copilot")
        c = made.clients[0]
        session = await runtime.new_session("auto", "SYSTEM")

        async def slow_delete(sid):
            await asyncio.sleep(0.05)
            c.deleted.append(sid)

        c.delete_session = slow_delete
        task = asyncio.ensure_future(runtime.end_session(session))
        for _ in range(3):  # the brain stopping the turn again and again
            await asyncio.sleep(0.01)
            task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert c.deleted == [session.session_id]  # deleted before the cancel went on
        await rt.close_all()

    asyncio.run(run())


@posix_only
def test_creating_a_home_waits_for_another_brains_sweep(tmp_path):
    import fcntl
    import threading

    root = tmp_path / "copilot-home"
    root.mkdir()
    fd = os.open(root / ".sweep.lock", os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)  # another brain is sweeping
    made_homes: list = []
    t = threading.Thread(target=lambda: made_homes.append(rt.PrivateHome.create(root, user_home=tmp_path / "x")))
    t.start()
    t.join(0.2)
    assert t.is_alive() and not [p for p in root.iterdir() if p.is_dir()]
    os.close(fd)
    t.join(5)
    assert made_homes and made_homes[0].path.exists()
    made_homes[0].remove()


def test_a_relative_data_dir_still_gives_an_absolute_home(tmp_path, made, monkeypatch):
    monkeypatch.chdir(tmp_path)

    async def run():
        await rt.acquire(Config(data_dir="saved"), client_factory=made(), path="/opt/copilot")
        c = made.clients[0]
        assert Path(c.home).is_absolute() and c.env["COPILOT_HOME"] == c.home
        assert Path(c.home).parent == tmp_path / "saved" / "copilot-home"
        await rt.close_all()

    asyncio.run(run())


def test_a_failed_client_setup_leaves_no_home_or_lock(tmp_path, monkeypatch):
    root = tmp_path / "data" / "copilot-home"

    def broken(path, env, home):
        raise ImportError("No module named 'copilot'")

    async def run():
        for _ in range(2):
            with pytest.raises(rt.CopilotError):
                await rt.acquire(Config(data_dir=str(tmp_path / "data")), client_factory=broken, path="/opt/copilot")

    asyncio.run(run())
    assert not [p for p in root.iterdir() if p.is_dir()] and not [h for h in rt._HOMES if h.path.parent == root]

    def bad_seed(path, user_home=None):
        raise OSError("disk full")

    monkeypatch.setattr(rt, "seed_home", bad_seed)
    with pytest.raises(OSError):
        rt.PrivateHome.create(root, user_home=tmp_path / "x")
    assert not [p for p in root.iterdir() if p.is_dir()] and not [h for h in rt._HOMES if h.path.parent == root]


def test_a_cancelled_start_up_removes_the_home_it_was_making(tmp_path, made, monkeypatch):
    import threading

    root = tmp_path / "data" / "copilot-home"
    release, entered = threading.Event(), threading.Event()
    create = rt.PrivateHome.create.__func__

    def slow_create(cls, *a, **kw):
        entered.set()
        release.wait(5)  # another brain holds the sweep lock
        return create(cls, *a, **kw)

    monkeypatch.setattr(rt.PrivateHome, "create", classmethod(slow_create))

    async def run():
        task = asyncio.ensure_future(
            rt.acquire(Config(data_dir=str(tmp_path / "data")), client_factory=made(), path="/opt/copilot")
        )
        await asyncio.to_thread(entered.wait, 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 1)  # the cancel never waits for the sweep lock
        release.set()
        for _ in range(100):
            await asyncio.sleep(0.02)
            if not [h for h in rt._HOMES if h.path.parent == root]:
                break

    asyncio.run(run())
    assert not made.clients
    assert not [p for p in root.iterdir() if p.is_dir()] and not [h for h in rt._HOMES if h.path.parent == root]


def test_concurrent_closes_all_wait_for_the_shutdown(tmp_path, made):
    async def run():
        runtime = await rt.acquire(Config(data_dir=str(tmp_path / "data")), client_factory=made(), path="/opt/copilot")
        c = made.clients[0]

        async def slow_stop():
            await asyncio.sleep(0.05)
            c.stopped = True

        c.stop = slow_stop
        first = asyncio.ensure_future(runtime.close())
        await asyncio.sleep(0)
        await runtime.close()  # a second closer (another failed session) returns only once it is done
        assert c.stopped and not runtime.home.path.exists()
        await first
        await rt.close_all()

    asyncio.run(run())


def test_sdk_log_records_are_redacted_tracebacks_and_all(tmp_path, made, capsys):
    import logging

    secret = "gho_" + "Ab1" * 12

    async def run():
        await rt.acquire(Config(data_dir=str(tmp_path / "data")), client_factory=made(), path="/opt/copilot")
        try:
            raise RuntimeError(f"bad credential {secret}")
        except RuntimeError:
            logging.getLogger("copilot.client").warning("start failed %s", secret, exc_info=True)
        await rt.close_all()

    asyncio.run(run())
    err = capsys.readouterr().err
    assert "start failed" in err and "RuntimeError" in err and secret not in err


def test_a_cancelled_close_still_stops_the_cli_and_removes_the_home(tmp_path, made):
    async def run():
        runtime = await rt.acquire(Config(data_dir=str(tmp_path / "data")), client_factory=made(), path="/opt/copilot")
        c = made.clients[0]

        async def slow_stop():
            await asyncio.sleep(0.05)
            c.stopped = True

        c.stop = slow_stop
        task = asyncio.ensure_future(runtime.close())
        for _ in range(3):
            await asyncio.sleep(0.01)
            task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert c.stopped and not runtime.home.path.exists()
        await rt.close_all()

    asyncio.run(run())


@pytest.mark.parametrize("stall", ["start", "create_session", "self_check"])
def test_a_cli_that_stalls_during_setup_times_out(tmp_path, made, monkeypatch, stall):
    monkeypatch.setattr(rt, "START_TIMEOUT_S", 0.05)
    monkeypatch.setattr(rt, "SESSION_TIMEOUT_S", 0.05)

    async def hang(*a, **k):
        await asyncio.sleep(3600)

    async def run():
        factory = made()
        p = provider(tmp_path, factory)
        if stall == "start":
            orig = factory

            def make(path, env, home):
                c = orig(path, env, home)
                c.start = hang
                return c

            p._factory = make
        else:
            await p.warm()
            c = made.clients[0]
            if stall == "create_session":
                c.create_session = hang
            else:
                real = c.create_session

                async def create(**opts):
                    s = await real(**opts)
                    s.rpc.tools.get_current_metadata = hang
                    return s

                c.create_session = create
        async with asyncio.timeout(2):
            with pytest.raises(rt.CopilotError) as e:
                await collect(p)
        assert e.value.kind == "transport"
        await rt.close_all()

    asyncio.run(run())


def test_two_runtimes_never_share_or_remove_each_others_home(tmp_path, made):
    async def run():
        cfg = Config(data_dir=str(tmp_path / "data"))
        a = await rt.acquire(cfg, client_factory=made(), path="/opt/copilot")
        b = await rt.acquire(cfg, client_factory=made(), path="/usr/local/bin/copilot")
        assert a.home.path != b.home.path and a.home.path.exists() and b.home.path.exists()
        await a.close()
        assert not a.home.path.exists() and b.home.path.exists()
        await rt.close_all()

    asyncio.run(run())


def test_a_session_that_cannot_be_deleted_retires_the_runtime(tmp_path, made):
    async def run():
        p = provider(tmp_path, made())

        async def no_delete(sid):
            raise RuntimeError("delete failed")

        await p.warm()
        c = made.clients[0]
        c.delete_session = no_delete
        await collect(p)
        assert c.stopped and not Path(c.home).exists()  # the record went with the home
        assert "press" in "".join(await collect(p)) and len(made.clients) == 2  # a fresh runtime
        await rt.close_all()

    asyncio.run(run())


@posix_only
def test_startup_sweeps_homes_of_dead_brains_but_never_a_running_one(tmp_path):
    root = tmp_path / "copilot-home"
    dead = root / "999999"
    dead.mkdir(parents=True)
    (dead / "session-state").mkdir()
    (dead / ".lock").write_text("")
    alive = root / "424242"
    alive.mkdir()
    fd = rt._try_lock(alive / ".lock")  # a running brain holds this one
    try:
        home = rt.PrivateHome.create(root, user_home=tmp_path / "nobody")
        assert not dead.exists() and alive.exists() and home.path.exists()
        assert rt._try_lock(home.path / ".lock") is None  # ours is locked while we run
        home.remove()
        assert not home.path.exists()
    finally:
        os.close(fd)


def test_a_sweep_skips_a_home_removed_while_it_looks(tmp_path, monkeypatch):
    root = tmp_path / "copilot-home"
    gone, dead = root / "111111-sdk-a", root / "999999-sdk-b"
    for home in (gone, dead):
        home.mkdir(parents=True)
    try_lock = rt._try_lock

    def racing(path):
        if path.parent == gone:
            shutil.rmtree(gone)  # its brain closed between is_dir() and the lock
        return try_lock(path)

    monkeypatch.setattr(rt, "_try_lock", racing)
    assert rt.sweep_homes(root) == 1 and not dead.exists() and not gone.exists()


def test_the_private_home_gets_the_account_list_only(tmp_path):
    user = tmp_path / "user"
    (user / ".copilot").mkdir(parents=True)
    cfg = {
        "loggedInUsers": [{"host": "https://github.com", "kind": "githubDotCom", "login": "octo"}],
        "lastLoggedInUser": {"host": "https://github.com", "login": "octo"},
        "trustedFolders": ["/somewhere"],
        "installedPlugins": [{"name": "x"}],
    }
    (user / ".copilot" / "config.json").write_text("// comment\n" + json.dumps(cfg), encoding="utf-8")
    home = tmp_path / "h"
    home.mkdir()
    assert rt.seed_home(home, user)
    assert set(json.loads((home / "config.json").read_text())) == {"loggedInUsers", "lastLoggedInUser"}
    cfg["lastLoggedInUser"]["login"] = "gho_" + "x" * 30  # never copy a token-shaped value
    (user / ".copilot" / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
    (home / "config.json").unlink()
    assert not rt.seed_home(home, user) and not (home / "config.json").exists()


def test_the_child_environment_has_no_tokens_and_no_downloads(tmp_path):
    env = {
        "HOME": str(tmp_path),
        "PATH": "/usr/bin:/bin",
        "GH_TOKEN": "t1" * 10,
        "GITHUB_TOKEN": "t2" * 10,
        "COPILOT_GITHUB_TOKEN": "t3" * 10,
        "OPENAI_API_KEY": "k" * 20,
        "COPILOT_CLI_PATH": "/elsewhere/copilot",
    }
    out = rt.runtime_env("/opt/copilot", str(tmp_path / "home"), env)
    assert not {"GH_TOKEN", "GITHUB_TOKEN", "COPILOT_GITHUB_TOKEN", "OPENAI_API_KEY", "COPILOT_CLI_PATH"} & set(out)
    assert out["COPILOT_SKIP_CLI_DOWNLOAD"] == "1" and out["COPILOT_AUTO_UPDATE"] == "false"
    assert out["COPILOT_TELEMETRY_DISABLED"] == "true" and out["COPILOT_HOME"] == str(tmp_path / "home")


def test_the_child_follows_the_same_proxy_settings_as_freefall(tmp_path):
    """Freefall's own requests honor the proxy variables (and the macOS proxy,
    which the CLI reads itself); the Copilot CLI gets the same variables."""
    env = {"HOME": str(tmp_path), "PATH": "/usr/bin", "HTTPS_PROXY": "http://proxy:3128", "NO_PROXY": "intranet"}
    out = rt.runtime_env("/opt/copilot", str(tmp_path / "home"), env)
    assert out["HTTPS_PROXY"] == "http://proxy:3128" and out["NO_PROXY"] == "intranet"


# ------------------------------------------------------------------ errors (8A)
@pytest.mark.parametrize(
    "text, kind",
    [
        ("Request models.list failed with message: Not authenticated. Please authenticate first.", "auth"),
        ("HTTP 402: premium request quota exhausted", "quota"),
        ("429 Too Many Requests", "rate"),
        ("model is disabled by your organization's policy", "policy"),
        ("Server protocol version 3 is below the minimum", "version"),
        ("connection closed by the runtime", "transport"),
        ("something new", "transport"),
    ],
)
def test_sdk_failures_map_to_a_kind_and_a_hint(text, kind):
    err = rt.classify(RuntimeError(text))
    assert isinstance(err, ProviderError) and err.kind == kind
    assert (err.hint != "") == (text != "something new")


def test_a_secret_cut_by_the_length_limit_is_still_redacted(monkeypatch):
    key = "zz9plural-z-alpha-synthetic-777"  # no known shape: only caught as a configured value
    monkeypatch.setenv("OPENAI_COMPATIBLE_API_KEY", key)
    err = rt.classify(RuntimeError("x" * 190 + key + " connection closed"))
    assert key[:6] not in str(err)


def test_a_token_in_an_sdk_error_never_reaches_the_message():
    err = rt.classify(RuntimeError("auth failed for Bearer abcdefghijklmnopqrstuvwxyz123456"))
    assert "abcdefghijklmnopqrstuvwxyz123456" not in str(err)
    bare = "gho_" + "Ab1" * 12  # a bare GitHub token, no Bearer prefix and not in the environment
    assert bare not in str(rt.classify(RuntimeError(f"token {bare} was rejected")))


# ------------------------------------------------------------------ tools (6A)
def test_freefall_tools_skip_copilot_permissions_and_report_errors_to_the_model():
    pytest.importorskip("copilot")
    seen = []

    async def handler(name, args):
        seen.append((name, args))
        if args.get("target") == "boom":
            raise ValueError("no such element")
        if args.get("target") == "leak":
            raise RuntimeError("HTTP 401 for token gho_" + "Ab1" * 12)
        return "queued"

    spec = ToolSpec(
        "click", "Click a visible element", {"type": "object", "properties": {"target": {"type": "string"}}}
    )
    (tool,) = rt.register_tools([spec], handler)
    assert tool.name == "click" and tool.skip_permission and tool.parameters == spec.parameters

    async def call(arguments):
        return await tool.handler(SimpleNamespace(arguments=arguments))

    ok = asyncio.run(call({"target": "Send"}))
    bad = asyncio.run(call(["not", "an", "object"]))
    boom = asyncio.run(call({"target": "boom"}))
    assert ok.result_type == "success" and ok.text_result_for_llm == "queued"
    assert bad.result_type == "failure" and "JSON object" in bad.text_result_for_llm
    leak = asyncio.run(call({"target": "leak"}))
    assert boom.result_type == "failure" and "no such element" in boom.text_result_for_llm
    assert leak.result_type == "failure" and "gho_" not in leak.text_result_for_llm
    assert seen == [("click", {"target": "Send"}), ("click", {"target": "boom"}), ("click", {"target": "leak"})]


# ------------------------------------------------------------------ finding the CLI (5A)
@pytest.fixture
def no_real_install(monkeypatch):
    real = chatgpt._candidate_dirs
    monkeypatch.setattr(rt, "_candidate_dirs", lambda home: [d for d in real(home) if d.startswith(str(home))])


def make_exe(path: Path, mode=0o755) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n", encoding="utf-8")
    path.chmod(mode)
    return path


@posix_only
def test_find_copilot_uses_trusted_folders_and_never_installs(tmp_path, no_real_install):
    home = tmp_path / "home"
    exe = make_exe(home / ".local/bin/copilot")
    assert rt.find_copilot(None, env={"PATH": "/usr/bin:/bin"}, home=home) == str(exe)
    assert rt.find_copilot(SimpleNamespace(copilot_bin="copilot"), env={}, home=home) is None  # relative
    writable = make_exe(tmp_path / "w/copilot", 0o757)
    assert rt.find_copilot(SimpleNamespace(copilot_bin=str(writable)), env={}, home=home) is None
    assert rt.find_copilot(None, env={"FREEFALL_COPILOT_BIN": str(exe)}, home=tmp_path / "x") == str(exe)
    assert rt.find_copilot(None, env={"PATH": ""}, home=tmp_path / "nobody") is None


def test_no_trusted_cli_means_an_install_hint(tmp_path, no_real_install, monkeypatch):
    monkeypatch.setattr(rt, "find_copilot", lambda config: None)

    async def run():
        p = copilot.CopilotProvider("", config=Config(data_dir=str(tmp_path)))
        with pytest.raises(rt.CopilotError) as e:
            await collect(p)
        assert e.value.kind == "install" and "trusted GitHub Copilot CLI" in str(e.value)

    asyncio.run(run())


def test_the_reused_codex_helpers_keep_their_shape():
    """5A: copilot_runtime reuses these chatgpt.py helpers unchanged. An
    upstream change to them must fail here, on the sync PR, not at runtime."""
    assert list(inspect.signature(chatgpt.trusted_executable).parameters) == ["path"]
    assert list(inspect.signature(chatgpt.child_env).parameters) == ["codex", "env", "home"]
    assert list(inspect.signature(chatgpt._candidate_dirs).parameters) == ["home"]
    assert list(inspect.signature(chatgpt._path_dirs).parameters) == ["env"]
    assert list(inspect.signature(chatgpt._safe_owner).parameters) == ["path"]


def test_a_cloned_repo_config_cannot_choose_the_copilot_binary(tmp_path, monkeypatch, capsys):
    import freefall.config as config

    monkeypatch.setattr(config, "CONFIG_PATHS", [tmp_path / "none.toml", config.CWD_CONFIG])
    (tmp_path / "repo").mkdir()
    monkeypatch.chdir(tmp_path / "repo")
    (tmp_path / "repo/freefall.toml").write_text(
        'copilot_bin = "/tmp/planted/copilot"\ncopilot_effort = "medium"\n', encoding="utf-8"
    )
    cfg = config.load_config()
    assert cfg.copilot_bin == "" and cfg.copilot_effort == "medium"
    assert "copilot_bin" in capsys.readouterr().err


# ------------------------------------------------------------------ registry and warm-up (14A)
def test_copilot_specs_resolve_and_warm_up_with_the_brain():
    for spec, model in [
        ("copilot:", "auto"),
        ("copilot:gpt-5.6-luna", "gpt-5.6-luna"),
        ("github-copilot:auto", "auto"),
    ]:
        p = get_provider(spec, Config())
        assert isinstance(p, copilot.CopilotProvider) and p.model == model and p.supports_images
    pytest.importorskip("websockets")
    from freefall.cli import _key_vendor
    from freefall.server import session as server_session

    assert _key_vendor("copilot:gpt-5.6-luna") is None and _key_vendor("github-copilot:") is None  # no API key

    assert {"copilot", "github-copilot"} <= server_session.WARM_VENDORS
