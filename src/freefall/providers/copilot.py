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

    If the SDK runtime cannot start (the SDK is missing or broken, the CLI
    speaks another protocol, or it does not answer), the provider falls back
    to `copilot-acp:` once, at start-up, never in the middle of a task, and
    says so (`fallback_reason`, brain.log). `copilot_fallback = "off"` turns
    that off. Sign-in and lockdown failures never fall back.

    stream(): acquire runtime -> new_session(no tools) -> send(text + JPEG blobs)
              assistant.message_delta -> Delta(text, offset)   (yielded at once)
              session.idle -> done   session.error -> CopilotError(kind, hint)
              cancelled / error -> session.abort(); always end_session()
"""

from __future__ import annotations

import asyncio
import sys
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


# Start-up failures where the ACP mode of the same CLI may still work.
FALLBACK_KINDS = {"sdk", "version", "transport"}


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
        self._acp: Any = None  # copilot-acp: provider, set once at start-up (4A)
        self.fallback_reason = ""
        self._live: Any = None  # the session of the turn streaming now (steering)
        self._started = False

    async def _runtime(self) -> rt.CopilotRuntime:
        """The shared runtime: the CLI keeps running between turns (and for
        every Copilot consumer) instead of starting every turn."""
        loop = asyncio.get_running_loop()
        if self._rt is None or self._rt.closed or self._rt.loop is not loop:
            self._rt = await rt.acquire(self.config, client_factory=self._factory, path=self._path)
        return self._rt

    async def _start(self) -> rt.CopilotRuntime | None:
        """The runtime, or None when this provider now runs through ACP. Only
        the first start may fall back; later failures are reported as they are."""
        if self._acp is not None:
            return None
        try:
            runtime = await self._runtime()
        except rt.CopilotError as exc:
            mode = str(getattr(self.config, "copilot_fallback", "acp") or "acp")
            if self._started or exc.kind not in FALLBACK_KINDS or mode != "acp":
                raise
            from .copilot_acp import CopilotAcpProvider

            self.fallback_reason = str(exc)
            self._acp = CopilotAcpProvider(
                self.model, config=self.config, path=self._path or rt.find_copilot(self.config)
            )
            self.name = f"copilot:{self.model} (via ACP)"
            print(f"copilot: using the Copilot CLI's ACP mode: {self.fallback_reason}", file=sys.stderr, flush=True)
            return None
        self._started = True  # from now on a failure is reported, never rerouted
        return runtime

    async def warm(self) -> None:
        """Start the shared runtime now (no session, nothing about the screen
        is sent) so the first request does not wait for it (14A)."""
        if await self._start() is None:
            await self._acp.warm()

    async def steer(
        self, text: str, *, images: Sequence[Frame] = (), mode: str = "immediate", source: str | None = None
    ) -> bool:
        """Send `text` (and frames) into the turn streaming now (SteerableProvider).
        Off unless copilot_steering is on; False when no turn is live or the
        send fails, so the brain falls back to stopping and replanning."""
        session = self._live
        if session is None or not getattr(self.config, "copilot_steering", False):
            return False
        if mode not in ("immediate", "enqueue"):
            raise ValueError("mode must be immediate or enqueue")
        try:
            async with asyncio.timeout(5):
                await session.send(text, attachments=attachments(images) or None, mode=mode, source=source)
        except Exception:
            return False  # a failed send changes nothing; an accepted one is never resent
        return session is self._live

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
        runtime = await self._start()
        if runtime is None:
            try:
                async for delta in self._acp.stream(messages, images=images, tools=tools, max_tokens=max_tokens):
                    yield delta
            finally:
                self.timing = self._acp.timing
            return
        system, text = build_prompt(messages)
        try:
            session = await runtime.new_session(self.model, system, effort=self.effort)
        except rt.CopilotError as exc:
            if exc.kind == "transport":  # the CLI died: start it again on the next request
                self._rt = None
                await runtime.close()
            raise
        queue: asyncio.Queue[Any] = asyncio.Queue()
        session.on(queue.put_nowait)
        finished = False
        dead = False
        offset = 0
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
            self._live = session
            while True:
                if deadline - loop.time() <= 0:
                    raise TimeoutError
                # A deadline per read, never around the yield (see chatgpt.py).
                async with asyncio.timeout_at(deadline):
                    ev = await queue.get()
                if getattr(ev, "agent_id", None):
                    continue  # never a sub-agent's text
                kind = _event_type(ev)
                data = getattr(ev, "data", None)
                if kind == "assistant.message_delta":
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
            self._live = None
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
