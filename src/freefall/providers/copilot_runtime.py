"""One locked-down GitHub Copilot runtime per event loop, shared by every
Copilot consumer (planner, decider, grounder, Live).

    copilot:  copilot decider  grounder  copilot-live:
          \\        |             |        /
           acquire()  (one shared runtime per event loop and CLI path)
                 |
                 | start: find_copilot() -> trusted path, trimmed env,
                 |        private home data_dir/copilot-home/<pid> (locked)
                 |        -> version range (2A) -> stored sign-in only (3A)
                 v
           new_session(): system_message=replace, only the Freefall tools
                 (skip_permission), every other permission denied, no
                 skills, custom instructions, MCP servers, extensions,
                 repo/host hooks, memory, infinite sessions or git ->
                 self-check (17A): exactly those tools, no skills, no MCP
                 servers, or the session is refused
                 |
           close_all() at shutdown (and atexit) -> stops the CLI, removes the home
           a session that cannot be deleted -> the runtime is retired and its
                 home removed, so no screenshot outlives the turn

Every runtime has its own home, <pid>-<tag>-<random>, locked for its life.
Homes left by a brain that crashed are removed at the next start: the sweep
removes any home whose lock nobody holds (a reused PID cannot keep a stale
home alive, and a live runtime's home is never touched).

Every SDK failure becomes a `CopilotError` with a `kind` and a hint (8A).
The SDK is imported lazily, so a missing or broken SDK only breaks Copilot.
"""

from __future__ import annotations

import asyncio
import atexit
import contextlib
import json
import logging
import os
import re
import secrets
import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Iterator, Sequence

from ..types import ToolSpec
from .base import ProviderError
from .chatgpt import _candidate_dirs, _path_dirs, _safe_owner, child_env, ownership_issue, trusted_executable

# SDK 2.0.14 is built against Copilot CLI 1.0.127 and speaks protocol 4.
MIN_CLI = (1, 0, 127)
MIN_PROTOCOL = 4
# The only sign-in Freefall accepts: the user's own `copilot login`. Not the
# GitHub CLI, not tokens from the environment (3A).
ALLOWED_AUTH = {"user"}

SIGN_IN_HINT = "Run `copilot login` in Terminal to sign in to GitHub Copilot, then try again."
INSTALL_HINT = (
    "Freefall could not find a trusted GitHub Copilot CLI. Install it yourself (see docs.github.com/copilot), "
    "run `copilot login`, or set copilot_bin / FREEFALL_COPILOT_BIN to its absolute path."
)
UPDATE_HINT = "Update GitHub Copilot CLI to {need} or later (`copilot update`), then try again."
OWNERSHIP_HINT = (
    "Freefall could not find a trusted GitHub Copilot CLI because file ownership checks are unavailable "
    "on this platform. Choose another provider."
)

# Copilot-owned telemetry off for the child process; never set by the user's env.
_CHILD_ENV = {
    "COPILOT_SKIP_CLI_DOWNLOAD": "1",
    "COPILOT_AUTO_UPDATE": "false",
    "COPILOT_TELEMETRY_DISABLED": "true",
}
# A session end (disconnect + delete) or a CLI stop that takes longer than this
# is abandoned: the runtime is stopped hard and its home removed.
END_TIMEOUT_S = 5.0
# Start-up (handshake, status, sign-in) and opening a session (with its
# self-check): a CLI that stops answering here is treated as dead.
START_TIMEOUT_S = 30.0
SESSION_TIMEOUT_S = 20.0
# Saved account list (host, kind, login) copied into the private home so the
# CLI can find the user's sign-in. Credentials stay in the system keychain.
_SEED_KEYS = ("loggedInUsers", "lastLoggedInUser")


class CopilotError(ProviderError):
    """A Copilot failure with a kind: auth | quota | policy | version | transport | rate | install | lockdown."""

    def __init__(self, kind: str, message: str, hint: str = ""):
        super().__init__(f"{message} {hint}".strip())
        self.kind = kind
        self.hint = hint


# (kind, pattern) checked in order against the SDK's error text and code.
_KINDS: list[tuple[str, re.Pattern[str]]] = [
    ("auth", re.compile(r"not authenticated|authenticate first|unauthori[sz]ed|\b401\b|sign.?in|logged out", re.I)),
    ("quota", re.compile(r"quota|premium request|\b402\b|out of (?:credits|requests)|usage limit", re.I)),
    ("rate", re.compile(r"rate.?limit|too many requests|\b429\b", re.I)),
    ("policy", re.compile(r"policy|not enabled|disabled by|not available for your|forbidden|\b403\b", re.I)),
    ("version", re.compile(r"protocol version|unsupported (?:runtime|version)|upgrade|incompatible", re.I)),
    (
        "transport",
        re.compile(r"connection|closed|broken pipe|eof|process exited|not running|timed? ?out|reset", re.I),
    ),
]
_HINTS = {
    "auth": SIGN_IN_HINT,
    "quota": "Your Copilot plan has no premium requests left for this model; pick another model or wait.",
    "rate": "GitHub Copilot is rate limiting requests; wait a moment and try again.",
    "policy": "This model or feature is turned off for your Copilot plan or organization; pick another model.",
    "version": UPDATE_HINT.format(need=".".join(map(str, MIN_CLI))),
    "transport": "The GitHub Copilot CLI stopped responding; Freefall will start it again on the next request.",
}


def classify(exc: BaseException | str) -> CopilotError:
    """Map any SDK failure to a CopilotError. The message is redacted in full
    before it is cut, so a cut can never leave part of a secret behind."""
    from ..redact import redact_provider_text

    if isinstance(exc, CopilotError):
        return exc
    code = str(getattr(exc, "error_code", "") or getattr(exc, "code", "") or "")
    text = f"{code} {exc}" if code else str(exc)
    shown = redact_provider_text(str(exc))[:200] or type(exc).__name__
    for kind, pattern in _KINDS:
        if pattern.search(text):
            return CopilotError(kind, f"GitHub Copilot: {shown}", _HINTS[kind])
    return CopilotError("transport", f"GitHub Copilot: {shown}", "")


# ------------------------------------------------------------------ finding the CLI
def find_copilot(config: Any = None, env: dict[str, str] | None = None, home: Path | None = None) -> str | None:
    """Absolute path to the user's Copilot CLI, or None. Looks only; never
    installs. Same rules as `chatgpt.find_codex`: an explicit `copilot_bin` /
    FREEFALL_COPILOT_BIN must be an absolute trusted path and nothing else is
    tried; otherwise the usual install folders, then absolute PATH folders."""
    if ownership_issue():
        return None
    env = os.environ if env is None else env
    explicit = (getattr(config, "copilot_bin", "") or env.get("FREEFALL_COPILOT_BIN") or "").strip()
    if explicit:
        p = os.path.expanduser(explicit)
        return trusted_executable(p) if os.path.isabs(p) else None
    seen: set[str] = set()
    for folder in [*_candidate_dirs(home or Path.home()), *_path_dirs(env)]:
        if folder in seen or not _safe_owner(Path(folder)):
            continue
        seen.add(folder)
        found = trusted_executable(os.path.join(folder, "copilot"))
        if found:
            return found
    return None


def runtime_env(copilot: str, home_dir: str, env: dict[str, str] | None = None) -> dict[str, str]:
    """The trimmed Codex environment (no keys, trusted PATH), plus the
    Copilot switches: no runtime download, no auto-update, no telemetry,
    and COPILOT_HOME set to the private home. Token variables never pass."""
    out = child_env(copilot, env)
    out.pop("CODEX_HOME", None)
    out.update(_CHILD_ENV)
    out["COPILOT_HOME"] = home_dir
    return out


_VERSION = re.compile(r"(\d+)\.(\d+)\.(\d+)")


def version_tuple(text: str | None) -> tuple[int, int, int] | None:
    m = _VERSION.search(text or "")
    return (int(m.group(1)), int(m.group(2)), int(m.group(3))) if m else None


def check_version(cli_version: str | None, protocol: int | None) -> None:
    """2A: the CLI must be at least MIN_CLI and speak protocol MIN_PROTOCOL+."""
    need = ".".join(map(str, MIN_CLI))
    v = version_tuple(cli_version)
    if v is None or v < MIN_CLI or protocol is None or int(protocol) < MIN_PROTOCOL:
        found = cli_version or "an unknown version"
        raise CopilotError(
            "version", f"GitHub Copilot CLI {found} is too old for Freefall.", UPDATE_HINT.format(need=need)
        )


def check_auth(status: Any) -> str:
    """3A: signed in with the user's own `copilot login`, nothing else.
    Returns the login (shown in doctor and Settings, never logged)."""
    if not getattr(status, "is_authenticated", False):
        raise CopilotError("auth", "GitHub Copilot is not signed in.", SIGN_IN_HINT)
    kind = str(getattr(status, "auth_type", "") or "")
    if kind not in ALLOWED_AUTH:
        raise CopilotError(
            "auth",
            f"GitHub Copilot is signed in through {kind or 'an unknown method'}, which Freefall does not use.",
            SIGN_IN_HINT,
        )
    return str(getattr(status, "login", "") or "")


# ------------------------------------------------------------------ private homes
def _strip_comments(text: str) -> str:
    return "\n".join(line for line in text.splitlines() if not line.strip().startswith("//"))


def seed_home(home: Path, user_home: Path | None = None) -> bool:
    """Copy only the saved account list from ~/.copilot/config.json. No tokens
    live there; a value shaped like one is never copied."""
    src = (user_home or Path.home()) / ".copilot" / "config.json"
    try:
        cfg = json.loads(_strip_comments(src.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return False
    seed = {k: cfg[k] for k in _SEED_KEYS if k in cfg}
    if not seed or re.search(r"gh[opsu]_|github_pat_", json.dumps(seed)):
        return False
    (home / "config.json").write_text(json.dumps(seed), encoding="utf-8")
    return True


def _try_lock(path: Path) -> int | None:
    """An exclusive lock on `path`, or None if another holder has it (another
    process, or another open of it in this one)."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    return fd


@contextlib.contextmanager
def _root_lock(root: Path) -> Iterator[None]:
    """A blocking, cross-process lock on root/.sweep.lock (held only briefly)."""
    fd = os.open(root / ".sweep.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(fd, msvcrt.LK_LOCK, 1)  # retries for up to ~10 s
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)  # releases the lock


def sweep_homes(root: Path) -> int:
    """Remove homes whose lock nobody holds (their brain is gone). Returns how many."""
    removed = 0
    if not root.is_dir():
        return 0
    for home in root.iterdir():
        if not home.is_dir() or home.is_symlink():
            continue
        try:
            fd = _try_lock(home / ".lock")
        except (FileNotFoundError, NotADirectoryError):
            continue  # its brain removed it just now (removal does not take the root lock)
        if fd is None:
            continue  # a running brain owns it
        os.close(fd)  # before removing: Windows cannot delete a locked file
        shutil.rmtree(home, ignore_errors=True)
        removed += 1
    return removed


@dataclass
class PrivateHome:
    """data_dir/copilot-home/<pid>: 0700, locked while this brain runs."""

    path: Path
    fd: int | None = None

    @classmethod
    def create(cls, root: Path, user_home: Path | None = None, tag: str = "sdk") -> PrivateHome:
        """A new home of its own, <pid>-<tag>-<random>: two runtimes (another
        CLI path or event loop, the ACP fallback, a replacement starting while
        the old one stops) never share or replace one."""
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        # Sweep, create and lock under one root lock: another brain's sweep
        # can never see this home between its mkdir and its lock.
        with _root_lock(root):
            sweep_homes(root)
            while True:
                path = root / f"{os.getpid()}-{tag}-{secrets.token_hex(4)}"
                try:
                    path.mkdir(mode=0o700)
                    break
                except FileExistsError:
                    continue
            fd = _try_lock(path / ".lock")
        home = cls(path, fd)
        _HOMES.add(home)
        try:
            seed_home(path, user_home)
        except BaseException:
            home.remove()
            raise
        return home

    def remove(self) -> None:
        _HOMES.discard(self)
        if self.fd is not None:
            try:
                os.close(self.fd)  # first: Windows cannot delete a locked file
            except OSError:
                pass
            self.fd = None
        shutil.rmtree(self.path, ignore_errors=True)

    def __hash__(self) -> int:
        return hash(self.path)


_HOMES: set[PrivateHome] = set()


@atexit.register
def _remove_homes() -> None:
    for home in list(_HOMES):
        home.remove()


# ------------------------------------------------------------------ tools
ToolHandler = Callable[[str, dict], Awaitable[str]]


def register_tools(specs: Sequence[ToolSpec], handler: ToolHandler) -> list[Any]:
    """6A: Freefall ToolSpecs as SDK tools. `handler(name, args)` returns the
    text the model sees; it must run Freefall's own gate. Bad arguments and
    handler errors go back to the model as a failed tool result, never raise."""
    from copilot.tools import Tool, ToolResult

    def make(spec: ToolSpec) -> Any:
        async def run(invocation: Any) -> Any:
            args = invocation.arguments if isinstance(invocation.arguments, dict) else None
            if args is None:
                return ToolResult(text_result_for_llm="arguments must be a JSON object", result_type="failure")
            try:
                text = await handler(spec.name, args)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # the model reads the error and can retry
                from ..redact import redact_provider_text

                # Redacted in full before the cut: no key reaches the model, not even half of one.
                return ToolResult(
                    text_result_for_llm=f"error: {redact_provider_text(str(exc))[:300]}", result_type="failure"
                )
            return ToolResult(text_result_for_llm=str(text), result_type="success")

        return Tool(
            name=spec.name,
            description=spec.description,
            parameters=spec.parameters or {"type": "object", "properties": {}},
            handler=run,
            skip_permission=True,  # Freefall's own gate decides, inside the handler
        )

    return [make(s) for s in specs]


def _deny_all(request: Any, invocation: Any) -> Any:
    from copilot.rpc import PermissionDecisionReject

    return PermissionDecisionReject(feedback="Freefall does not allow this.")


def _names(result: Any, attr: str) -> list[str]:
    """Names in result.<attr>. A missing or null list raises: an answer the
    self-check cannot read must fail closed, never count as empty."""
    items = result.get(attr) if isinstance(result, dict) else getattr(result, attr, None)
    if not isinstance(items, (list, tuple)):
        raise ValueError(f"no {attr} list in the answer")
    out = []
    for x in items:
        name = getattr(x, "name", None) or (x.get("name") if isinstance(x, dict) else None)
        out.append(str(name or x))
    return out


async def self_check(session: Any, allowed: Sequence[str]) -> None:
    """17A: the session must expose exactly Freefall's tools, no skills and
    no MCP servers. A renamed SDK option must never silently re-enable them."""
    try:
        tools = sorted(_names(await session.rpc.tools.get_current_metadata(), "tools"))
        skills = _names(await session.rpc.skills.list(), "skills")
        servers = _names(await session.rpc.mcp.list(), "servers")
    except Exception as exc:
        raise CopilotError(
            "lockdown", f"could not confirm the Copilot session is locked down ({classify(exc)})"
        ) from exc
    if tools != sorted(allowed) or skills or servers:
        raise CopilotError(
            "lockdown",
            f"the Copilot session is not locked down (tools {tools}, skills {skills}, MCP {servers}); stopped.",
            UPDATE_HINT.format(need=".".join(map(str, MIN_CLI))) + " Report this if it persists.",
        )


# ------------------------------------------------------------------ runtime
class _RedactedStderr(logging.Handler):
    """The SDK logs start-up and session failures with their tracebacks
    before Freefall sees them; they reach stderr (and brain.log) only after
    redaction, the whole formatted record at once."""

    def emit(self, record: logging.LogRecord) -> None:
        from ..redact import redact_provider_text

        try:
            sys.stderr.write(redact_provider_text(self.format(record)) + "\n")
            sys.stderr.flush()
        except Exception:  # never handleError(): it would print the record unredacted
            pass


def redact_sdk_logs() -> None:
    """Route every `copilot.*` log record through _RedactedStderr only."""
    log = logging.getLogger("copilot")
    if not any(isinstance(h, _RedactedStderr) for h in log.handlers):
        handler = _RedactedStderr()
        handler.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
        log.addHandler(handler)
    log.propagate = False


async def _see_through(cleanup: Awaitable[None]) -> None:
    """Run `cleanup` to the end however many cancels arrive meanwhile, then
    let the cancel go on."""
    task = asyncio.ensure_future(cleanup)
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
    if cancelled or task.cancelled():
        raise asyncio.CancelledError
    task.result()


def _default_client_factory(path: str, env: dict[str, str], home: str) -> Any:
    from copilot import CopilotClient, RuntimeConnection

    conn = RuntimeConnection.for_spawned_stdio(path=path, env=env, working_directory=home, base_directory=home)
    # Not mode="empty": SDK 2.0.14 then sets COPILOT_DISABLE_KEYTAR=1, which
    # hides the user's `copilot login` from the CLI. "coding-agent" keeps the
    # keychain; every feature it would turn on is turned off per session in
    # new_session() and proved off by self_check() before anything is sent.
    return CopilotClient(mode="coding-agent", runtime=conn, github={"use_logged_in_user": True})


@dataclass
class CopilotRuntime:
    """The shared client for one event loop and CLI path."""

    path: str
    home: PrivateHome
    client: Any
    loop: asyncio.AbstractEventLoop
    login: str = ""
    cli_version: str = ""
    closed: bool = False
    sessions: set[str] = field(default_factory=set)
    _closing: asyncio.Future | None = field(default=None, repr=False)

    async def new_session(
        self,
        model: str,
        system: str,
        *,
        tools: Sequence[Any] = (),
        streaming: bool = True,
        effort: str = "",
        on_pre_tool_use: Callable[..., Any] | None = None,
    ) -> Any:
        names = [t.name for t in tools]

        async def pre_tool_use(inp: Any, inv: Any) -> dict:
            name = inp.get("toolName") if isinstance(inp, dict) else getattr(inp, "tool_name", "")
            if name not in names:
                return {"permissionDecision": "deny", "permissionDecisionReason": "not a Freefall tool"}
            if on_pre_tool_use is not None:
                return await on_pre_tool_use(inp, inv)
            return {"permissionDecision": "allow"}

        opts: dict[str, Any] = {
            "system_message": {"mode": "replace", "content": system},  # 11A: never Copilot's own agent prompt
            "tools": {"definitions": list(tools), "available_tools": names},
            "permissions": {"on_request": _deny_all},
            "hooks": {
                "handlers": {"on_pre_tool_use": pre_tool_use},
                "enable_repository_hooks": False,
                "enable_host_hooks": False,
            },
            "state": {"infinite_sessions": {"enabled": False}, "memory": {"enabled": False}},
            "skills": {"enabled": False},
            "instructions": {"skip_custom_instructions": True},
            "mcp": {"servers": {}, "enable_apps": False},
            "extensions": {"enabled": False},
            "github": {"telemetry_enabled": False},
            "git": {"enable_host_git_operations": False, "coauthor_enabled": False},
            "events": {"streaming": streaming},
        }
        if model and model != "auto":
            opts["model"] = model
        if effort:
            opts["inference"] = {"reasoning_effort": effort}
        try:
            async with asyncio.timeout(SESSION_TIMEOUT_S):
                session = await self.client.create_session(**opts)
        except TimeoutError as exc:
            raise CopilotError("transport", "the GitHub Copilot CLI did not open a session in time") from exc
        except Exception as exc:
            raise classify(exc) from exc
        self.sessions.add(session.session_id)
        try:
            try:
                async with asyncio.timeout(SESSION_TIMEOUT_S):
                    await self_check(session, names)
            except TimeoutError as exc:
                raise CopilotError("transport", "the GitHub Copilot CLI did not answer the lockdown check") from exc
        except BaseException:
            await self.end_session(session)
            raise
        return session

    async def end_session(self, session: Any) -> None:
        """Disconnect and delete the session record (it holds screenshots).
        If it cannot be deleted in END_TIMEOUT_S, the runtime is retired and
        its home (with the record) removed; the next request starts a fresh
        one. A cancel arriving meanwhile (the brain stopping the turn) waits
        for this to finish first, so no record is ever left behind."""
        await _see_through(self._end(session))  # bounded by END_TIMEOUT_S

    async def _end(self, session: Any) -> None:
        sid = getattr(session, "session_id", "")
        try:
            async with asyncio.timeout(END_TIMEOUT_S):
                try:
                    await session.disconnect()
                except Exception:
                    pass
                await self.client.delete_session(sid)
        except Exception:  # failed or stalled: never hold up Stop or the next request
            await self.close()
        self.sessions.discard(sid)

    async def close(self) -> None:
        """Stop the CLI (bounded, then forced) and remove the home. A cancel
        arriving meanwhile waits for this to finish, so nothing is left behind.
        Every caller, not just the first, returns only once it is done."""
        if self._closing is None:
            self.closed = True
            self._closing = asyncio.ensure_future(self._close())
        await _see_through(self._closing)

    async def _close(self) -> None:
        try:
            async with asyncio.timeout(END_TIMEOUT_S):
                await self.client.stop()
        except Exception:
            try:
                await self.client.force_stop()
            except Exception:
                pass
        self.home.remove()


_RUNTIMES: dict[tuple[int, str], CopilotRuntime] = {}
_LOCKS: dict[tuple[int, str], tuple[asyncio.AbstractEventLoop, asyncio.Lock]] = {}


async def acquire(
    config: Any = None,
    *,
    client_factory: Callable[[str, dict[str, str], str], Any] | None = None,
    path: str | None = None,
) -> CopilotRuntime:
    """The shared runtime for this event loop and CLI path, started if needed.
    It lives until close_all() or exit; a closed one is replaced."""
    loop = asyncio.get_running_loop()
    path = path or await asyncio.to_thread(find_copilot, config)
    if not path:
        raise CopilotError("install", OWNERSHIP_HINT if ownership_issue() else INSTALL_HINT)
    key = (id(loop), path)
    if key not in _LOCKS or _LOCKS[key][0] is not loop:
        _LOCKS[key] = (loop, asyncio.Lock())
    async with _LOCKS[key][1]:
        rt = _RUNTIMES.get(key)
        if rt is None or rt.closed or rt.loop is not loop:
            rt = await _start(config, path, loop, client_factory or _default_client_factory)
            _RUNTIMES[key] = rt
        return rt


async def close_all() -> None:
    """Stop this loop's Copilot runtimes and remove their homes (shutdown,
    tests). Runtimes of another loop cannot be stopped from here: their homes
    go at exit, and the CLI ends when this process does."""
    loop = asyncio.get_running_loop()
    for key, runtime in list(_RUNTIMES.items()):
        if runtime.loop is loop:
            _RUNTIMES.pop(key, None)
            await runtime.close()


def _remove_made_home(making: asyncio.Future) -> None:
    if not making.cancelled() and making.exception() is None:
        making.result().remove()


async def _start(
    config: Any, path: str, loop: asyncio.AbstractEventLoop, factory: Callable[..., Any]
) -> CopilotRuntime:
    # Absolute: the CLI runs with the home as its working folder and would
    # resolve a relative COPILOT_HOME beneath it, away from the seeded home.
    data_dir = Path(getattr(config, "data_dir", "") or Path.home() / ".freefall").expanduser().resolve()
    redact_sdk_logs()
    making = asyncio.ensure_future(asyncio.to_thread(PrivateHome.create, data_dir / "copilot-home"))
    try:
        home = await asyncio.shield(making)
    except asyncio.CancelledError:
        # The worker may still be waiting for the sweep lock; never wait for it
        # here, but remove whatever home it makes once it is done.
        making.add_done_callback(_remove_made_home)
        raise
    try:
        client = factory(path, runtime_env(path, str(home.path)), str(home.path))
    except BaseException as exc:  # SDK import or client set-up failed: leave no home or lock behind
        home.remove()
        if isinstance(exc, Exception):
            raise classify(exc) from exc
        raise
    rt = CopilotRuntime(path=path, home=home, client=client, loop=loop)
    try:
        try:
            async with asyncio.timeout(START_TIMEOUT_S):  # the SDK's RPCs wait forever by default
                await client.start()
                status = await client.get_status()
                auth = await client.get_auth_status()
        except TimeoutError as exc:
            raise CopilotError("transport", f"the GitHub Copilot CLI did not start in {START_TIMEOUT_S:.0f} s") from exc
        except Exception as exc:
            raise classify(exc) from exc
        rt.cli_version = str(getattr(status, "version", "") or "")
        check_version(rt.cli_version, getattr(status, "protocol_version", None))
        rt.login = check_auth(auth)
    except BaseException:
        await rt.close()
        raise
    return rt
