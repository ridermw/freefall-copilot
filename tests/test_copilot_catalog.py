"""The Copilot plan's models for the model picker: from the user's own CLI,
cached like the public catalogs, only enabled models, `auto` left out."""

from __future__ import annotations

from types import SimpleNamespace

from freefall import catalog
from freefall.config import Config


def info(mid, vision=True, tools=True, state="ModelPolicyState.ENABLED", prompt=200000):
    return SimpleNamespace(
        id=mid,
        name=mid.upper(),
        policy=SimpleNamespace(state=state) if state is not None else None,
        capabilities=SimpleNamespace(
            supports=SimpleNamespace(vision=vision, tool_calls=tools), limits=SimpleNamespace(max_prompt_tokens=prompt)
        ),
    )


def test_copilot_models_keep_only_enabled_real_models():
    rows = [
        info("auto"),
        info("gpt-5.6-luna"),
        info("off-model", state="ModelPolicyState.DISABLED"),
        info("x", vision=False),
    ]
    models = [m for m in (catalog._copilot(r) for r in rows) if m]
    assert [m.id for m in models] == ["gpt-5.6-luna", "x"]
    assert models[0].drives_freefall() and not models[1].drives_freefall() and models[0].context == 200000
    assert catalog._copilot(info("no-policy", state=None)).id == "no-policy"  # unknown policy: shown


def test_the_copilot_catalog_is_cached_like_the_others(tmp_path):
    cfg = Config(data_dir=str(tmp_path))
    calls = []

    def lister(c):
        calls.append(c)
        return [catalog.Model("gpt-5.6-luna", "GPT", True, True)]

    cat = catalog.load("copilot", cfg, now=lambda: 1000.0, copilot_lister=lister)
    assert cat.source == "network" and [m.id for m in cat.models] == ["gpt-5.6-luna"]
    again = catalog.load("copilot", cfg, now=lambda: 2000.0, copilot_lister=lister)
    assert again.source == "cache" and len(calls) == 1

    def broken(c):
        raise catalog.CatalogError("GitHub Copilot is not signed in. Run `copilot login`")

    stale = catalog.load("copilot", cfg, now=lambda: 1000.0 + catalog.TTL_S + 1, copilot_lister=broken)
    assert stale.source.startswith("stale cache") and "copilot login" in stale.source


def test_a_copilot_cli_that_stops_answering_the_model_list_times_out(monkeypatch):
    import asyncio

    import pytest

    from freefall.providers import copilot_runtime as rt

    closed = []

    async def hang():
        await asyncio.sleep(60)

    async def acquire(cfg):
        return SimpleNamespace(client=SimpleNamespace(list_models=hang))

    async def close_all():
        closed.append(True)

    monkeypatch.setattr(rt, "acquire", acquire)
    monkeypatch.setattr(rt, "close_all", close_all)
    monkeypatch.setattr(catalog, "COPILOT_LIST_TIMEOUT_S", 0.05)
    with pytest.raises(catalog.CatalogError, match="did not list its models in"):
        catalog.copilot_models(Config())
    assert closed == [True]  # the CLI is stopped either way


def test_freefall_models_accepts_copilot():
    from freefall.cli import build_parser

    args = build_parser().parse_args(["models", "--provider", "copilot", "--vision", "--tools", "--json"])
    assert args.catalog_vendor == "copilot"
