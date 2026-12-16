"""`copilot` decider: typed decisions on the shared Copilot runtime.

Never runs the real Copilot CLI or a model: the fake SDK client from
test_copilot_provider.py gets a `typed` hook that plays the model.

    typed(schema, prompt) -> a schema instance | raises
"""

from __future__ import annotations

import asyncio

import pytest
from test_copilot_provider import FakeClient, FakeSession, ev

from freefall.config import Config
from freefall.decide import get_decider
from freefall.decide import copilot as cd
from freefall.decide.base import MalformedDecision, addressed_to_agent, risk, step_done, target
from freefall.providers import copilot_runtime as rt
from freefall.safety.gate import SafetyGate
from freefall.types import Frame

FRAME = Frame(b"\xff\xd8jpeg", 64, 40, 0.0)
pytest.importorskip("pydantic")


async def _typed(self, text, schema, attachments=None, timeout=None):
    self.sent.append((text, attachments))
    self.client.typed_calls += 1
    return self.client.typed(schema, text)


FakeSession.send_and_wait_typed = _typed


@pytest.fixture
def made(tmp_path):
    clients: list[FakeClient] = []

    def factory(**over):
        def make(path, env, home):
            c = FakeClient(path, env, home, typed_calls=0, **over)
            clients.append(c)
            return c

        return make

    factory.clients = clients
    return factory


def decider(tmp_path, factory, model=""):
    cfg = Config(data_dir=str(tmp_path / "data"))
    return cd.CopilotDecider(model, config=cfg, client_factory=factory, cli_path="/opt/copilot")


def answer(schema, **values):
    fields = schema.model_fields
    return schema(**{name: fields[name].annotation(**values[name]) for name in fields})


def run(coro):
    async def wrapped():
        try:
            return await coro
        finally:
            await rt.close_all()

    return asyncio.run(wrapped())


def test_the_default_model_and_spec_names():
    d = get_decider("copilot", Config())
    assert isinstance(d, cd.CopilotDecider) and d.name == "copilot:claude-haiku-5.5"
    assert get_decider("github-copilot:gpt-5.6-luna", Config()).name == "copilot:gpt-5.6-luna"


def test_each_question_kind_gets_a_closed_enum_schema():
    qs = [addressed_to_agent(), target(["Send", "Cancel"]), risk(5)]
    schema = cd.answer_model(qs).model_json_schema()
    text = str(schema)
    assert "minimum" not in text and "maximum" not in text  # some providers reject numeric bounds
    defs = schema["$defs"]
    assert defs["Q_target"]["properties"]["choice"]["enum"] == ["Send", "Cancel"]
    assert defs["Q_risk"]["properties"]["score"]["enum"] == [0, 1, 2, 3, 4]
    assert all(d.get("additionalProperties") is False for d in defs.values())
    assert schema["additionalProperties"] is False and set(schema["required"]) == {q.name for q in qs}


def test_typed_answers_come_back_as_freefall_answers(tmp_path, made):
    def typed(schema, text):
        return answer(schema, addressed_to_agent={"probability": 0.9}, target={"choice": "Send"}, risk={"score": 3})

    d = decider(tmp_path, made(typed=typed))
    qs = [addressed_to_agent(), target(["Send", "Cancel"]), risk(5)]
    out = run(d.decide(qs, text="press Send", images=[FRAME]))
    assert [(a.name, a.probability, a.choice, a.score) for a in out] == [
        ("addressed_to_agent", 0.9, None, None),
        ("target", None, "Send", None),
        ("risk", None, None, 3.0),
    ]
    assert all(a.backend == "copilot:claude-haiku-5.5" for a in out)
    s = made.clients[0].sessions[0]
    assert s.opts["system_message"]["mode"] == "replace" and s.opts["tools"]["available_tools"] == []
    assert s.sent[0][1] == [{"type": "blob", "data": FRAME.b64(), "mimeType": "image/jpeg"}]


def test_one_session_is_reused_then_rotated_and_deleted(tmp_path, made):
    d = decider(tmp_path, made(typed=lambda schema, text: answer(schema, step_done={"probability": 0.2})))

    async def go():
        for _ in range(cd.ROTATE + 1):
            await d.decide([step_done()], images=[FRAME])

    run(go())
    c = made.clients[0]
    assert len(c.sessions) == 2 and c.deleted[0] == c.sessions[0].session_id
    assert len(c.sessions[0].sent) == cd.ROTATE


@pytest.mark.parametrize("bad", [{"probability": 1.7}, {"probability": -0.1}])
def test_an_out_of_range_answer_is_malformed_so_the_gate_asks(tmp_path, made, bad):
    d = decider(tmp_path, made(typed=lambda schema, text: answer(schema, step_done=bad)))
    with pytest.raises(MalformedDecision):
        run(d.decide([step_done()]))


def test_an_answer_outside_the_schema_is_malformed(tmp_path, made):
    def typed(schema, text):
        return schema.model_validate_json('{"step_done": {"probability": "yes"}}')

    d = decider(tmp_path, made(typed=typed))
    with pytest.raises(MalformedDecision):
        run(d.decide([step_done()]))


@pytest.mark.parametrize(
    "exc, kind",
    [
        (RuntimeError("Not authenticated. Please authenticate first."), "auth"),
        (RuntimeError("429 Too Many Requests"), "rate"),
        (ConnectionResetError("connection reset"), "transport"),
        (TimeoutError(), "transport"),
    ],
)
def test_an_unreachable_decider_raises_so_the_gate_uses_its_offline_check(tmp_path, made, exc, kind):
    def typed(schema, text):
        raise exc

    d = decider(tmp_path, made(typed=typed))
    with pytest.raises(rt.CopilotError) as e:
        run(d.decide([step_done()]))
    assert e.value.kind == kind and d._structured is None


@pytest.mark.parametrize(
    "exc",
    [
        RuntimeError("Execution failed: 400 output_config.format.schema: For 'integer' type, minimum not supported"),
        AttributeError("send_and_wait_typed"),
    ],
)
def test_typed_output_that_is_unsupported_falls_back_to_the_json_prompt(tmp_path, made, exc):
    def typed(schema, text):
        raise exc

    script = [
        ev("assistant.message", content='{"answers":[{"name":"step_done","type":"predicate","probability":0.8}]}')
    ]
    d = decider(tmp_path, made(typed=typed, script=[*script, ev("session.idle")]))

    async def go():
        first = await d.decide([step_done()], text="did it open?")
        second = await d.decide([step_done()], text="and now?")
        return first, second

    first, second = run(go())
    assert first[0].probability == 0.8 and second[0].probability == 0.8
    assert d._structured is not None and first[0].backend == "structured:copilot:claude-haiku-5.5"
    assert made.clients[0].typed_calls == 1  # typed output is not retried


def test_a_cancelled_decision_aborts_and_retires_the_session(tmp_path, made):
    gate = asyncio.Event()

    def typed(schema, text):
        raise AssertionError("unreachable")

    d = decider(tmp_path, made(typed=typed))

    async def slow(self, text, schema, attachments=None, timeout=None):
        await gate.wait()

    async def go():
        await d._get_session()
        session = d._session
        session.send_and_wait_typed = slow.__get__(session)
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.05):
                await d.decide([step_done()])
        return session

    session = run(go())
    assert session.aborted and made.clients[0].deleted == [session.session_id] and d._session is None


def test_a_risky_press_still_asks_when_copilot_scores_it_low(tmp_path, made, monkeypatch):
    """The name floor fires for a risky element whatever the decider says."""
    from brain_host import as_brain_host

    from freefall.commands import parse_line

    as_brain_host(monkeypatch, "macos")

    d = decider(tmp_path, made(typed=lambda schema, text: answer(schema, risk={"score": 0})))
    gate = SafetyGate(d, platform="macos")

    async def go():
        harmless = await gate.assess(parse_line("click 70 74"), FRAME, under='link "Report 01"')
        risky = await gate.assess(parse_line("click 70 74"), FRAME, under='button "Delete selected"')
        return harmless, risky

    harmless, risky = run(go())
    assert harmless.action == "allow" and "copilot" in harmless.backend
    assert risky.action == "confirm"
