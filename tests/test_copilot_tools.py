"""Typed Copilot tools (`copilot_tools = true`): every call becomes the same
command line, and that line passes the same parser and safety gate.

    FakeSession script ("call", name, args) -> the registered tool's handler
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest
from test_copilot_provider import MSGS, FakeClient, FakeSession, ev

from freefall.commands import parse_line
from freefall.config import Config
from freefall.providers import copilot, copilot_tools as ct
from freefall.providers import copilot_runtime as rt
from freefall.types import Frame

FRAME = Frame(b"\xff\xd8jpeg", 64, 40, 0.0)
pytest.importorskip("copilot")

_play = FakeSession.send


async def _send(self, text, attachments=None):
    """Plays ("call", name, args) script items by running the session's tool."""
    self.sent.append((text, attachments))
    tools = {t.name: t for t in self.opts["tools"]["definitions"]}

    async def play():
        for e in self.client.script:
            if isinstance(e, tuple) and e[0] == "call":
                result = await tools[e[1]].handler(SimpleNamespace(arguments=e[2]))
                self.client.results.append((e[1], result.result_type, result.text_result_for_llm))
                continue
            for h in self.handlers:
                h(e)
            await asyncio.sleep(0)

    self.client.tasks.append(asyncio.ensure_future(play()))
    return "m1"


@pytest.fixture(autouse=True)
def _typed_fake(monkeypatch):
    monkeypatch.setattr(FakeSession, "send", _send)


def made(**over):
    clients: list[FakeClient] = []

    def make(path, env, home):
        c = FakeClient(path, env, home, results=[], **over)
        clients.append(c)
        return c

    make.clients = clients
    return make


def provider(tmp_path, factory):
    cfg = Config(data_dir=str(tmp_path / "data"), copilot_tools=True)
    return copilot.CopilotProvider("gpt-5.6-luna", config=cfg, client_factory=factory, cli_path="/opt/copilot")


def run(coro):
    async def wrapped():
        try:
            return await coro
        finally:
            await rt.close_all()

    return asyncio.run(wrapped())


@pytest.mark.parametrize(
    "name, args, line",
    [
        ("click", {"x": 412, "y": 230}, "click 412 230"),
        ("click", {"x": 1, "y": 2, "button": "right", "count": 2}, "click 1 2 right x2"),
        ("click", {"element": 7}, "click #7"),
        ("double", {"x": 5, "y": 6}, "double 5 6"),
        ("move", {"x": 5, "y": 6}, "move 5 6"),
        ("drag", {"x1": 1, "y1": 2, "x2": 3, "y2": 4}, "drag 1 2 3 4"),
        ("scroll", {"x": 5, "y": 6, "dx": 0, "dy": -3}, "scroll 5 6 0 -3"),
        ("type", {"text": 'say "hi" \\ now'}, 'type "say \\"hi\\" \\\\ now"'),
        ("type", {"text": "x", "element": 3}, 'type #3 "x"'),
        ("press", {"keys": "cmd+t"}, "press cmd+t"),
        ("press", {"element": 2}, "press #2"),
        ("focus", {"element": 2}, "focus #2"),
        ("open", {"name": "Safari"}, 'open "Safari"'),
        ("wait", {"ms": 300}, "wait 300"),
        ("say", {"text": "ok"}, 'say "ok"'),
        ("done", {"summary": "opened a tab"}, 'done "opened a tab"'),
    ],
)
def test_each_tool_call_becomes_the_line_the_model_would_have_written(name, args, line):
    assert ct.to_line(name, args) == line
    if "#" not in line:  # element lines need the table the model was shown
        cmd = parse_line(line)
        assert cmd is not None and cmd.verb == name


@pytest.mark.parametrize(
    "name, args",
    [
        ("click", {"x": "412", "y": 230}),
        ("click", {"x": 1, "y": 2, "count": 9}),
        ("click", {"x": 1, "y": 2, "button": "side"}),
        ("type", {"text": "two\nlines"}),
        ("press", {"keys": "cmd t; rm -rf"}),
        ("wait", {"ms": 10**9}),
        ("done", {"summary": ""}),
        ("shell", {"cmd": "ls"}),
        ("click", ["not", "an", "object"]),
    ],
)
def test_bad_arguments_are_refused(name, args):
    with pytest.raises(ValueError):
        ct.to_line(name, args)


def test_tool_calls_stream_as_lines_through_a_session_with_exactly_those_tools(tmp_path):
    factory = made(
        script=[
            ("call", "press", {"keys": "cmd+t"}),
            ("call", "type", {"text": "news"}),
            ("call", "click", {"x": 1, "y": "bad"}),
            ev("assistant.message", content="I pressed cmd+t."),
            ev("session.idle"),
        ]
    )
    p = provider(tmp_path, factory)
    out = run(_collect(p))
    assert out == 'press cmd+t\ntype "news"\n'  # chat text is not a line when tools were used
    c = factory.clients[0]
    s = c.sessions[0]
    assert s.opts["tools"]["available_tools"] == ct.NAMES
    assert all(t.skip_permission for t in s.opts["tools"]["definitions"])
    assert s.opts["system_message"]["content"].startswith(ct.PREAMBLE)
    assert c.results[0][1] == "success" and "safety gate" in c.results[0][2]
    assert c.results[2][1] == "failure" and "integer" in c.results[2][2]


def test_text_lines_still_count_when_no_tool_was_called(tmp_path):
    factory = made(script=[ev("assistant.message", content='done "ok"'), ev("session.idle")])
    assert run(_collect(provider(tmp_path, factory))) == 'done "ok"\n'


def test_only_freefall_tools_pass_the_pre_tool_use_hook(tmp_path):
    factory = made()
    p = provider(tmp_path, factory)
    run(_collect(p))
    hook = factory.clients[0].sessions[0].opts["hooks"]["handlers"]["on_pre_tool_use"]

    async def check():
        return [(await hook({"toolName": n}, {}))["permissionDecision"] for n in ("click", "bash", "view")]

    assert asyncio.run(check()) == ["allow", "deny", "deny"]


def test_a_denied_tool_call_never_reaches_the_computer(tmp_path, monkeypatch):
    """The gate decides on the line a tool call became, as for any provider."""
    from brain_host import as_brain_host
    from test_brain import make

    from freefall.decide.fake import FakeDecider

    as_brain_host(monkeypatch, "macos")
    factory = made(script=[("call", "click", {"x": 10, "y": 10}), ev("session.idle")])
    brain, _, backend, _ = make('done "x"\n', decider=FakeDecider({"risk": 4}), platform="macos", max_turns=1)
    brain.provider = provider(tmp_path, factory)
    brain.cfg.dry_run = False
    brain.gate.live = True  # no confirm callback: an unconfirmed risky action is denied

    async def go():
        try:
            return await brain.run("send it")
        finally:
            await rt.close_all()

    result = asyncio.run(go())
    assert result.timings[0].command == "click 10 10" and result.timings[0].extra["verdict"] == "deny"
    assert backend.posted == []  # high risk, nobody confirmed: nothing reached the computer


async def _collect(p):
    return "".join([d async for d in p.stream(MSGS, images=[FRAME])])


def test_the_tool_schemas_are_closed_json_schemas():
    for spec in ct.SPECS:
        assert spec.parameters["type"] == "object" and spec.parameters["additionalProperties"] is False
        json.dumps(spec.parameters)
