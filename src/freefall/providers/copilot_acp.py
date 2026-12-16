"""`copilot-acp:` — GitHub Copilot through its Agent Client Protocol mode.

The fallback for `copilot:` when the Copilot SDK cannot run (4A), and also
available on its own (`--provider copilot-acp:<model>`). It is the generic
`acp:` provider (upstream walidboulanouar/freefall#841, by 7-e1even) with a
built-in preset for the user's own `copilot` CLI:

    <trusted copilot> --acp --no-custom-instructions --disable-builtin-mcps
        --available-tools --deny-tool shell --deny-tool write [--model <m>]

- Same trusted-binary lookup as `copilot:` (`copilot_bin` / FREEFALL_COPILOT_BIN,
  never from ./freefall.toml), same trimmed environment, no runtime download,
  no telemetry, and its own private home `data_dir/copilot-home/<pid>-acp-<random>`
  (locked, swept when its brain is gone, removed at exit).
- The model sees no tools (`--available-tools` with none listed), shell and
  writes are denied, no custom instructions or built-in MCP servers load.
  On top of that the ACP client refuses every tool call and request (acp.py).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from . import acp, chatgpt
from . import copilot_runtime as rt

LOCKDOWN = (
    "--acp",
    "--no-custom-instructions",
    "--disable-builtin-mcps",
    "--available-tools",
    "--deny-tool",
    "shell",
    "--deny-tool",
    "write",
)
LABEL = "the GitHub Copilot CLI (ACP)"


def argv_for(path: str, model: str) -> list[str]:
    argv = [path, *LOCKDOWN]
    if model and model not in ("auto", "default"):
        argv += ["--model", model]
    return argv


class CopilotAcpProvider(acp.AcpProvider):
    """`acp:` with the Copilot preset: private home and Copilot's switches."""

    def __init__(self, model: str = "", *, config: Any = None, path: str | None = None, **kw: Any):
        self.model = "auto" if model in ("", "default", "auto") else model
        self.config = config
        self._home: rt.PrivateHome | None = None
        data_dir = Path(getattr(config, "data_dir", "") or Path.home() / ".freefall").expanduser().resolve()
        problem = None if path else (chatgpt.ownership_issue() or rt.INSTALL_HINT)
        kw.setdefault("transport_factory", self._transport)
        super().__init__(
            "copilot",
            argv=argv_for(path, self.model) if path else None,
            problem=problem,
            workdir=str(data_dir / "copilot-acp-workdir"),
            **kw,
        )
        self.name = f"copilot-acp:{self.model}"
        self.label = LABEL
        self._data_dir = data_dir

    def _transport(self, argv: list[str], cwd: str | None) -> chatgpt.Transport:
        if self._home is None or not self._home.path.exists():
            self._home = rt.PrivateHome.create(self._data_dir / "copilot-home", tag="acp")
        env = rt.runtime_env(argv[0], str(self._home.path))
        return chatgpt.ProcessTransport(argv, cwd, env=env, label=LABEL)


def create(model: str, config: Any) -> CopilotAcpProvider:
    return CopilotAcpProvider(model, config=config, path=rt.find_copilot(config))
