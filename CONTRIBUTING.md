# Contributing

Thanks for helping. A few rules keep this project safe to run on people's machines.

## Setup

```bash
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -e ".[dev]"
.venv/bin/python -m pytest
```

### Windows development

From the checkout in PowerShell:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
.\.venv\Scripts\python.exe -m pytest
```

Keep Win32 calls behind platform checks. Test event encoding with a fake dispatcher, use synthetic frames, and bind local test servers to loopback only. The Swift app builds on macOS only.

## Before you open a pull request (outside contributors)

This fork is maintained by one person. CI and Copilot review cost real time and
money, so workflows on pull requests from outside contributors **don't run until
a maintainer approves them**. A maintainer approves only pull requests that
show the contributor has already done the work below. Pull requests without it
are closed without running CI.

1. **Open an issue first** for anything beyond a small fix, and wait for a reply
   before writing the code.
2. **Run `make ci` on your own machine** (see the merge gate below) until it
   passes. Paste its last lines into the "`make ci` output" section of the
   pull request template.
3. **Review your own change.** If you have GitHub Copilot, run `/review` in
   Copilot CLI (or your editor) on your own Copilot plan, not this
   repository's, and fix what it finds.
4. **Keep it small:** one change per pull request, with tests (see Rules).
5. **Fill in every section of the pull request template** and tick the
   checklist honestly.

## The merge gate: `make ci`

Nothing merges unless `make ci` passes. CI runs the same targets, one job per
part, on every pull request into `main` (macOS and Linux; Windows runs the same pytest and
cargo commands). On macOS the Python, Rust and Swift parts and the clean
install share one `macos` job, because GitHub runs at most five macOS jobs at
once per account. It stops at the first problem:

| Part | Target | What it checks |
| --- | --- | --- |
| Lint | `make ci-lint` | `ruff check`, `ruff format --check`, `cargo fmt --check`; mypy prints its error count (report only for now) |
| Schema | `make ci-schema` | the protocol schema is valid, its examples validate, the brain's frames match it |
| Python | `make ci-python` | every test, with line coverage at or above the floor in the Makefile (macOS) |
| Rust | `make ci-rust` | `cargo clippy -D warnings` (also for the Windows backends), every client test |
| Swift | `make ci-swift` | `swift build` and `swift test` (macOS only) |
| Security | `make ci-security` | gitleaks on the full history; pip-audit on every pin and lock; cargo-deny (advisories, licenses, crates.io only); actionlint, zizmor and the workflow policy; the leak scan |

`make fmt` formats Python and Rust and applies the safe lint fixes. The tools
are pinned and checksum-verified into `.tools/` by `scripts/ci/tools.sh`
(`make tools`); Rust is the pinned toolchain from rustup (`rustup toolchain
install 1.98.1 --component clippy,rustfmt` and `rustup target add
x86_64-pc-windows-msvc --toolchain 1.98.1`).

Run `make tools` to install the full set. Individual CI targets install only
their required binaries and share the same pinned Python tools environment
when needed. The standalone `make ci-leaks` and `make ci-conflicts` scans
use an existing project interpreter or Python 3.11+ on the path.
`make ci-workflows` checks the tool selection. To run just that check
offline, use `sh scripts/ci/test_tools.sh`.

Workflow policy (checked by `make ci-workflows`): no `pull_request_target`,
every action pinned by full commit SHA, a read-only token by default, a
timeout on every job, no `continue-on-error`. A test that cannot pass on
Windows yet is skipped by name in `tests/conftest.py` with its reason and
issue, never the whole job.


## Rules

1. **Tests stay offline.** No network, no real screen injection. Use `providers/fake.py`, `decide/fake.py`, `httpx.MockTransport` and synthetic frames.
2. **Dry-run stays the default.** Anything that injects input must go through `act/executor.py`, the safety gate and the kill switch.
3. **No vendor SDKs.** Provider adapters use httpx directly and follow `providers/base.py` (`create(model, config)`, set `self.timing`, never put keys in errors).
4. **No remote telemetry or analytics,** ever. Local JSONL only.
5. **Pin exact versions** for any new dependency and explain why it is needed.
6. **No secrets in code, tests, fixtures or git history.**

## Adding a provider

1. Add `src/freefall/providers/<vendor>.py` with `create(model, config) -> Provider`.
2. Register the vendor alias in `providers/__init__.py` (`VENDORS`).
3. Add a key env var default in `config.py` (`DEFAULT_KEY_ENVS`) and a base URL if needed.
4. Add a mocked streaming test in `tests/test_providers.py`.

## Adding a decider

Implement `decide/base.py`'s `Decider` protocol in `decide/<name>.py` with `create(spec_rest, config)`, register it in `decide/__init__.py`, and test it with a mocked transport.

## Windows and Linux clients

The Windows and Linux clients are Rust, in `clients/` (shared core plus one
crate per OS); every test runs on any OS with fake backends:
`make test-clients`. The wire protocol is `protocol/freefall-protocol.v1.json`;
change it first, then the brain and the clients (`make test-protocol`). Layout,
technology choice and the first tasks per OS: `clients/MONOREPO.md`.

## Style

Python 3.11+, type hints, small modules, plain docstrings that say why. Run `make ci` before sending a change.

## Fork: syncing upstream

This fork (ridermw/freefall-copilot) adds GitHub Copilot to upstream Freefall
and merges upstream's `main` in regularly. Changes stay additive so the
merges stay small. Public `main` is never rebased or force-pushed.

- A weekly workflow (`.github/workflows/upstream-check.yml`) opens one issue
  when upstream has commits this fork lacks, and closes it once synced.
- `make sync-upstream` merges upstream `main` into `sync/upstream-<date>-<sha>`,
  re-applies the fork identity (`make fork-identity`), checks it, pushes and
  opens a PR. You push it, so CI and the Copilot review run.
- Merge sync PRs with a **merge commit**, never squash or rebase.

When the merge stops on a conflict, resolve it on the sync branch and commit.
Then run `python3 scripts/fork_identity.py`, commit whatever it changed
(`git commit -am "Fork identity after the upstream merge"`), check with
`python3 scripts/fork_identity.py --check && make ci`, push and open the PR,
so the pushed commit has the fork links, not only your working tree. Where
the fork touches upstream files:

| Upstream file | Fork change | On conflict |
|---|---|---|
| README, docs/, install.sh, update.py, CODEOWNERS, SECURITY.md | links point at the fork (`scripts/fork_identity.py`) | take upstream's text for upstream's lines, then run `make fork-identity` |
| README "About this fork", the fork's provider rows and notes, lines ending `<!-- keep-upstream -->` | fork-only text (disclaimer, credits) | always keep it; `tests/test_fork_identity.py` fails if the disclaimer or credits go |
| `pyproject.toml`, `scripts/brain-lock*.txt` | the Copilot SDK pins | keep both sides' pins, then `python3 scripts/dmg_brain.py lock` (regenerates both locks) |
| `providers/__init__.py` `VENDORS` | `copilot`, `github-copilot`, `copilot-acp` | keep both sides' entries |
| `config.py` | `copilot_bin` (untrusted from ./freefall.toml), `copilot_effort`, `copilot_fallback` | keep both sides |
| `cli.py` `_key_vendor` no-key set | the Copilot vendors | keep both sides |
| `server/session.py` `WARM_VENDORS` | the Copilot vendors | keep one set with both sides' entries |
| `providers/acp.py`, `tests/test_acp_provider.py` | upstream PR #841, merged early | take upstream's version if #841 merged upstream |
| `redact.py` | GitHub token shapes | take upstream's if it added them (#261), keep ours otherwise |

Fork-only files (`scripts/fork_identity.py`, `scripts/sync_upstream.sh`,
`TODOS.md`, and the Copilot provider files `providers/copilot*.py` and
`tests/test_copilot*.py` as they land) never conflict. Once the Copilot
runtime has landed, `tests/test_copilot_provider.py` also checks the
`chatgpt.py` helpers it reuses; if upstream changed them, adapt
`copilot_runtime.py` in the sync PR. The table above lists the fork's
touchpoints in upstream files as the Copilot PRs land; until one has, its
row does not apply.
