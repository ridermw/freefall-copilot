"""This fork names ridermw/freefall-copilot wherever upstream named itself, so
installs, update checks and links reach the fork's builds, not upstream's."""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path

from freefall import update

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "fork_identity.py"
_spec = importlib.util.spec_from_file_location("fork_identity", SCRIPT)
assert _spec and _spec.loader
fi = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fi)


def test_update_feed_and_installer_point_at_the_fork():
    assert update.FEED_REPO == "ridermw/freefall-copilot"
    script = (ROOT / "docs" / "install.sh").read_text(encoding="utf-8")
    assert re.search(r"^REPO='ridermw/freefall-copilot'$", script, re.M)
    assert "curl -fsSL https://ridermw.github.io/freefall-copilot/install.sh | sh" in script


def test_tree_has_no_upstream_links_left(capsys):
    assert fi.main(["--check"]) == 0, capsys.readouterr().out


def test_readme_credits_upstream_and_disclaims_affiliation():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "## About this fork" in readme
    assert "https://github.com/walidboulanouar/freefall" in readme
    assert "Not affiliated with, or endorsed by, GitHub" in readme
    assert (ROOT / "LICENSE").read_text(encoding="utf-8").startswith("MIT License")


def test_rewrite_moves_links_and_is_idempotent():
    text = (
        "see https://github.com/walidboulanouar/freefall/releases\n"
        "curl -fsSL https://walidboulanouar.github.io/freefall/install.sh | sh\n"
        "REPO='walidboulanouar/freefall'\n"
        'FEED_REPO = "walidboulanouar/freefall"\n'
        "* @walidboulanouar\n"
        "git clone https://github.com/walidboulanouar/freefall && cd freefall\n"
        "git clone https://github.com/walidboulanouar/freefall\ncd freefall\nmake app\n"
        "git clone https://github.com/walidboulanouar/freefall.git && cd freefall\n"
    )
    once = fi.rewrite(text)
    assert "walidboulanouar" not in once
    assert once == (
        "see https://github.com/ridermw/freefall-copilot/releases\n"
        "curl -fsSL https://ridermw.github.io/freefall-copilot/install.sh | sh\n"
        "REPO='ridermw/freefall-copilot'\n"
        'FEED_REPO = "ridermw/freefall-copilot"\n'
        "* @ridermw\n"
        "git clone https://github.com/ridermw/freefall-copilot && cd freefall-copilot\n"
        "git clone https://github.com/ridermw/freefall-copilot\ncd freefall-copilot\nmake app\n"
        "git clone https://github.com/ridermw/freefall-copilot.git && cd freefall-copilot\n"
    )
    assert fi.rewrite(once) == once


def test_upstream_domain_pages_move_to_fork_pages():
    text = (
        '<link rel="canonical" href="https://freefall.run/vs/opensky">\n'
        '"url": "https://freefall.run/vs/openai-skydive",\n'
        '<meta property="og:url" content="https://freefall.run/alternatives/openai-skydive">\n'
    )
    out = fi.rewrite(text)
    assert "freefall.run" not in out
    assert "https://ridermw.github.io/freefall-copilot/freefall-vs-opensky/" in out
    assert "https://ridermw.github.io/freefall-copilot/freefall-vs-openai-skydive/" in out
    assert "https://ridermw.github.io/freefall-copilot/best-openai-skydive-alternatives/" in out
    assert fi.leftovers("see https://freefall.run/blog\n") == [1]


def test_keep_lines_and_other_repos_are_left_alone():
    keep = f"Fork of [Freefall](https://github.com/walidboulanouar/freefall). {fi.KEEP}\n"
    other = "https://github.com/walidboulanouar/freefall-extras and https://github.com/someone/freefall\n"
    assert fi.rewrite(keep + other) == keep + other
    assert fi.leftovers(keep) == []
    assert fi.leftovers(other) == [1]
