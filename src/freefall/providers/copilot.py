"""GitHub Copilot planner: plans through the user's own Copilot CLI with the
GitHub Copilot SDK.

`copilot:<model>` (alias `github-copilot:`) runs the `copilot` CLI the user
installed and signed in with (`copilot login`), over stdio, through the shared
locked-down runtime in `copilot_runtime.py`. People with a Copilot plan can
then run Freefall without an API key. `copilot:` alone uses Copilot's auto
model routing.

Each `stream()` call is one session with one turn: the brain sends a fresh
system prompt and context every turn, so no history is kept in Copilot, and
the session record (it holds the screenshots) is deleted when the turn ends.

The model writes command lines as plain text, so they go through the same
LineParser, safety gate and mode (dry-run, background, drive) as every other
text provider. It has no tools at all: the session self-check refuses to run
if any tool, skill or MCP server is present.

    stream(): acquire runtime -> new_session(no tools) -> send(text + JPEG blobs)
              assistant.message_delta -> Delta(text, offset)   (yielded at once)
              session.idle -> done   session.error -> CopilotError(kind, hint)
              cancelled / error -> session.abort(); always end_session()
"""

from __future__ import annotations

import asyncio
from typing import Any, AsyncIterator, Sequence

from . import copilot_runtime as rt
from .base import Delta, Frame, Message, StreamTiming, ToolSpec


def build_prompt(messages: Sequence[Message]) -> tuple[str, str]:
    """(system prompt, user text). The system prompt replaces Copilot's own."""
    system = "\n\n".join(m.content for m in messages if m.role == "system" and m.content)
    convo = [m for m in messages if m.role != "system" and m.content]
    if len(convo) == 1:
        text = convo[0].content
    else:
        text = "\n\n".join(f"[{m.role}]\n{m.content}" for m in convo)
    return system, text or "Look at the screen and choose the next commands."


def attachments(images: Sequence[Frame]) -> list[dict]:
    """Screen frames as inline blobs: never written to disk by Freefall."""
    return [{"type": "blob", "data": f.b64(), "mimeType": f.mime} for f in images]


def _event_type(ev: Any) -> str:
    t = getattr(ev, "type", "")
    return str(getattr(t, "value", t))


class CopilotProvider:
    """Plans with the user's GitHub Copilot plan through their own Copilot CLI."""

    supports_images = True
    supports_audio_in = False
    coordinate_space = "pixels"

    def __init__(
        self,
        model: str = "",
        *,
        config: Any = None,
        effort: str = "",
        client_factory: Any = None,
        cli_path: str | None = None,
        turn_timeout_s: float = 90.0,
    ):
        self.model = "auto" if model in ("", "default", "auto") else model
        self.name = f"copilot:{self.model}"
        self.config = config
        self.effort = effort
        self._factory = client_factory
        self._path = cli_path
        self.turn_timeout_s = turn_timeout_s
        self.timing = StreamTiming()
        self._rt: rt.CopilotRuntime | None = None

    async def _runtime(self) -> rt.CopilotRuntime:
        """The shared runtime: the CLI keeps running between turns (and for
        every Copilot consumer) instead of starting every turn."""
        loop = asyncio.get_running_loop()
        if self._rt is None or self._rt.closed or self._rt.loop is not loop:
            self._rt = await rt.acquire(self.config, client_factory=self._factory, path=self._path)
        return self._rt

    async def warm(self) -> None:
        """Start the shared runtime now (no session, nothing about the screen
        is sent) so the first request does not wait for it (14A)."""
        await self._runtime()

    async def close(self) -> None:
        """Forget the runtime; the CLI itself stops at rt.close_all() or exit."""
        self._rt = None

    async def stream(
        self,
        messages: list[Message],
        *,
        images: Sequence[Frame] = (),
        tools: Sequence[ToolSpec] = (),
        max_tokens: int = 800,
    ) -> AsyncIterator[str]:
        self.timing = StreamTiming()
        runtime = await self._runtime()
        system, text = build_prompt(messages)
        queue: asyncio.Queue[Any] = asyncio.Queue()
        typed = bool(getattr(self.config, "copilot_tools", False))
        tools: list[Any] = []
        if typed:  # Freefall's actions as typed tools; each call comes back as its command line
            from . import copilot_tools as ct

            async def on_tool(name: str, args: dict) -> str:
                queue.put_nowait(("line", ct.to_line(name, args)))
                return "Queued. It goes through Freefall's safety gate; the next screenshot shows the result."

            tools = rt.register_tools(ct.SPECS, on_tool)
            system = ct.PREAMBLE + system
        try:
            session = await runtime.new_session(self.model, system, tools=tools, effort=self.effort)
        except rt.CopilotError as exc:
            if exc.kind == "transport":  # the CLI died: start it again on the next request
                self._rt = None
                await runtime.close()
            raise
        session.on(queue.put_nowait)
        finished = False
        dead = False
        offset = 0
        held: list[str] = []  # typed mode: chat text, used only if no tool was called
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.turn_timeout_s  # covers send() too: a CLI may never acknowledge it
        try:
            try:
                async with asyncio.timeout_at(deadline):
                    await session.send(text, attachments=attachments(images))
            except TimeoutError:
                raise
            except Exception as exc:
                raise rt.classify(exc) from exc
            self.timing.mark_headers()
            while True:
                if deadline - loop.time() <= 0:
                    raise TimeoutError
                # A deadline per read, never around the yield (see chatgpt.py).
                async with asyncio.timeout_at(deadline):
                    ev = await queue.get()
                if isinstance(ev, tuple):  # a typed tool call, as its command line
                    self.timing.mark_token()
                    yield Delta(ev[1] + "\n", offset)
                    offset += len(ev[1]) + 1
                    continue
                if getattr(ev, "agent_id", None):
                    continue  # never a sub-agent's text
                kind = _event_type(ev)
                data = getattr(ev, "data", None)
                if typed and kind in ("assistant.message_delta", "assistant.message"):
                    if kind == "assistant.message":
                        held.append(str(getattr(data, "content", "") or ""))
                elif kind == "assistant.message_delta":
                    delta = str(getattr(data, "delta_content", "") or "")
                    if delta:
                        self.timing.mark_token()
                        yield Delta(delta, offset)
                        offset += len(delta)
                elif kind == "assistant.message" and offset == 0:
                    content = str(getattr(data, "content", "") or "")
                    if content:  # streaming gave nothing: the whole reply at once
                        self.timing.mark_token()
                        yield Delta(content, 0)
                        offset = len(content)
                elif kind == "assistant.usage":
                    self.timing.input_tokens = getattr(data, "input_tokens", self.timing.input_tokens)
                    self.timing.output_tokens = getattr(data, "output_tokens", self.timing.output_tokens)
                elif kind == "session.error":
                    code = getattr(data, "error_code", "") or getattr(data, "error_type", "")
                    raise rt.classify(f"{code} {getattr(data, 'message', '')}".strip())
                elif kind == "session.idle":
                    finished = True
                    if typed and offset == 0 and "".join(held).strip():
                        # The model wrote its lines as text after all: the
                        # parser and the safety gate decide what they are.
                        self.timing.mark_token()
                        yield Delta("".join(held).strip() + "\n", 0)
                    break
        except TimeoutError as exc:
            dead = True  # a CLI that went quiet without an error is restarted too
            raise rt.CopilotError(
                "transport", f"the Copilot turn took longer than {self.turn_timeout_s:.0f} s"
            ) from exc
        except rt.CopilotError as exc:
            if exc.kind == "transport":
                dead = True
            raise
        finally:
            if not finished:
                # Stopped (Esc twice, a new utterance, an error): stop Copilot too.
                try:
                    async with asyncio.timeout(3):
                        await session.abort()
                except BaseException:  # never hold up cancellation
                    pass
            await runtime.end_session(session)
            if dead:
                # The CLI stopped answering: close it for every consumer, so
                # the next request starts a fresh one.
                self._rt = None
                await runtime.close()
            self.timing.mark_done()


def create(model: str, config: Any) -> CopilotProvider:
    return CopilotProvider(model, config=config, effort=getattr(config, "copilot_effort", "") or "")
