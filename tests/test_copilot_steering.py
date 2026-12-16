"""Steering (copilot_steering): a stale plan or a new request goes into the
running Copilot turn instead of stopping it; lines written before it never run.

    provider.steer() -> session.send(mode=immediate|enqueue, source)
    Brain.steer()    -> lines parsed before an immediate steer are dropped
    Session.steer_running() -> "then ..." queues, a correction steers now,
                                stop words and other cases keep "busy"
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from test_copilot_provider import MSGS, FakeClient

from freefall.config import Config
from freefall.providers import copilot
from freefall.providers import copilot_runtime as rt
from freefall.providers.base import SteerableProvider
from freefall.types import Frame

FRAME = Frame(b"\xff\xd8jpeg", 64, 40, 0.0)


def made():
    clients: list[FakeClient] = []

    def make(path, env, home):
        c = FakeClient(path, env, home, script=["hang"])
        clients.append(c)
        return c

    make.clients = clients
    return make


def provider(tmp_path, factory, steering=True):
    cfg = Config(data_dir=str(tmp_path / "d"), copilot_fallback="off", copilot_steering=steering)
    return copilot.CopilotProvider("auto", config=cfg, client_factory=factory, cli_path="/opt/copilot")


def test_the_copilot_provider_is_steerable():
    assert isinstance(copilot.CopilotProvider("auto", config=Config()), SteerableProvider)


def test_steering_reaches_only_a_live_turn_and_only_when_on(tmp_path):
    async def run():
        factory = made()
        p = provider(tmp_path, factory)
        assert not await p.steer("x")  # no turn streaming
        gen = p.stream(MSGS, images=[FRAME])
        task = asyncio.ensure_future(gen.__anext__())
        await asyncio.sleep(0.05)
        s = factory.clients[0].sessions[0]
        sends = []

        async def send(text, attachments=None, mode=None, source=None):
            sends.append((text, attachments, mode, source))

        s.send = send
        assert await p.steer("the screen changed", images=[FRAME], source="system")
        assert await p.steer("then open Mail", mode="enqueue")
        assert sends[0] == (
            "the screen changed",
            [{"type": "blob", "data": FRAME.b64(), "mimeType": "image/jpeg"}],
            "immediate",
            "system",
        )
        assert sends[1][2:] == ("enqueue", None)
        with pytest.raises(ValueError):
            await p.steer("x", mode="later")

        async def broken(*a, **k):
            raise ConnectionResetError("gone")

        s.send = broken
        assert not await p.steer("x")  # a failed send changes nothing
        p.config.copilot_steering = False
        assert not await p.steer("x")  # off: never steers
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task  # the turn ends (cancelled): no live session any more
        assert p._live is None and not await p.steer("x")
        await rt.close_all()

    asyncio.run(run())


class SteeringFake:
    """A steerable planner whose first line is overtaken by a steer."""

    name = "steer-fake"
    supports_images = True
    supports_audio_in = False

    def __init__(self):
        self.brain = None
        self.steers = []
        self.timing = None

    async def steer(self, text, *, images=(), mode="immediate", source=None):
        self.steers.append((text, mode, source))
        return True

    async def stream(self, messages, *, images=(), tools=(), max_tokens=800):
        yield "click 10 10\n"  # stale: written before the steer below
        assert await self.brain.steer("the screen changed", source="system")
        yield "click 20 20\n"
        yield 'done "ok"\n'


def test_lines_written_before_a_steer_never_run(monkeypatch):
    from brain_host import as_brain_host
    from test_brain import make

    as_brain_host(monkeypatch, "macos")
    brain, _, backend, _ = make('done "x"\n', platform="macos", max_turns=1)
    fake = SteeringFake()
    fake.brain = brain
    brain.provider = fake
    result = asyncio.run(brain.run("t"))
    assert fake.steers == [("the screen changed", "immediate", "system")]
    ran = [t.command for t in result.timings]
    assert "click 10 10" not in ran and "click 20 20" in ran
    assert [e.kind for e in backend.posted].count("mouse_down") == 1


def test_a_brain_without_a_steerable_provider_never_steers():
    from test_brain import make

    brain, _, _, _ = make('done "x"\n')
    assert not asyncio.run(brain.steer("x"))


def session_stub(steering=True, steered=True, running=True):
    calls = []

    async def steer(text, *, images=(), mode="immediate", source=None):
        calls.append((text, mode))
        return steered

    brain = SimpleNamespace(steer=steer, transcript=[])
    job = SimpleNamespace(done=lambda: not running)
    task = SimpleNamespace(id=7, title="write the report")
    s = SimpleNamespace(
        planning=brain,
        job=job,
        current=7,
        stopping=False,
        acting=False,
        cfg=SimpleNamespace(copilot_steering=steering),
        ring=SimpleNamespace(newest=lambda: FRAME),
        tasks=SimpleNamespace(get=lambda i: task if i == 7 else None),
        describe=lambda t: {"id": t.id, "title": t.title},
    )
    return s, calls


@pytest.mark.parametrize(
    "text, mode",
    [("use the second file instead", "immediate"), ("then also email it to Bob", "enqueue")],
)
def test_a_users_request_while_planning_steers_the_running_task(text, mode):
    Session = pytest.importorskip("freefall.server.session").Session
    s, calls = session_stub()
    out = asyncio.run(Session.steer_running(s, text, True))
    assert out == {"id": 7, "title": "write the report"} and calls == [(text, mode)]
    assert s.planning.transcript == [text]


@pytest.mark.parametrize(
    "kw, text, user",
    [
        ({"steering": False}, "use the second file", True),  # off (the default)
        ({}, "stop", True),  # Stop is the app's job, never a steer
        ({}, "use the second file", False),  # not the user's own request
        ({"running": False}, "use the second file", True),  # nothing running: a new task
        ({"steered": False}, "use the second file", True),  # the provider could not take it
    ],
)
def test_other_cases_keep_todays_behavior(kw, text, user):
    Session = pytest.importorskip("freefall.server.session").Session
    s, _ = session_stub(**kw)
    assert asyncio.run(Session.steer_running(s, text, user)) is None
