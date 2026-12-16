#!/usr/bin/env python3
"""Point this fork's links, installer and update feed at ridermw/freefall-copilot.

Run after every upstream merge (`make fork-identity`). It is idempotent.
`--check` lists what still points at upstream and exits 1, for CI.

    upstream link ──(file in FILES, line without KEEP)──> fork link
    release notes, CHANGELOG, research/  ──> untouched (history)
    a line ending in KEEP (credits)       ──> untouched
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

UPSTREAM = "walidboulanouar/freefall"
FORK = "ridermw/freefall-copilot"
KEEP = "<!-- keep-upstream -->"
ROOT = Path(__file__).resolve().parent.parent

# Not a following "-" or word character, so freefall-copilot is never rewritten twice.
_END = r"(?![\w-])"
RULES: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"walidboulanouar\.github\.io/freefall" + _END), "ridermw.github.io/freefall-copilot"),
    (re.compile(r"github\.com/walidboulanouar/freefall" + _END), "github.com/ridermw/freefall-copilot"),
    (re.compile(r"(['\"])walidboulanouar/freefall\1"), r"\1ridermw/freefall-copilot\1"),
    (re.compile(r"^(\*\s+)@walidboulanouar$"), r"\1@ridermw"),
    # Upstream's own domain for three pages; the fork serves them from Pages.
    (
        re.compile(r"https://freefall\.run/vs/opensky" + _END),
        "https://ridermw.github.io/freefall-copilot/freefall-vs-opensky/",
    ),
    (
        re.compile(r"https://freefall\.run/vs/openai-skydive" + _END),
        "https://ridermw.github.io/freefall-copilot/freefall-vs-openai-skydive/",
    ),
    (
        re.compile(r"https://freefall\.run/alternatives/openai-skydive" + _END),
        "https://ridermw.github.io/freefall-copilot/best-openai-skydive-alternatives/",
    ),
]
UPSTREAM_MARKS = re.compile(r"walidboulanouar|freefall\.run")
# Whole-text rules, after RULES. They only match fork links, never a KEEP line.
# The clone lands in freefall-copilot/, so `cd` there (same line or the next).
TEXT_RULES: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(r"(github\.com/ridermw/freefall-copilot(?:\.git)?(?: && |\n))cd freefall" + _END),
        r"\1cd freefall-copilot",
    ),
]

FILES = [
    "README.md",
    "SECURITY.md",
    ".github/CODEOWNERS",
    "src/freefall/update.py",
    "docs/install.sh",
    "docs/404.html",
    "docs/robots.txt",
    "docs/sitemap.xml",
    "docs/llms.txt",
    "docs/index.html",
    "docs/what-leaves-your-computer/index.html",
    "docs/best-openai-skydive-alternatives/index.html",
    "docs/freefall-vs-openai-skydive/index.html",
    "docs/freefall-vs-opensky/index.html",
    "docs/openai-skydive-alternative-france-eu/index.html",
    "docs/openai-skydive-alternative-linux/index.html",
    "docs/openai-skydive-alternative-windows/index.html",
]


def rewrite(text: str) -> str:
    out = []
    for line in text.splitlines(keepends=True):
        if KEEP not in line:
            for pattern, repl in RULES:
                line = pattern.sub(repl, line)
        out.append(line)
    text = "".join(out)
    for pattern, repl in TEXT_RULES:
        text = pattern.sub(repl, text)
    return text


def leftovers(text: str) -> list[int]:
    """1-based line numbers that still name upstream (repo, Pages or freefall.run) outside a KEEP line."""
    return [n for n, line in enumerate(text.splitlines(), 1) if UPSTREAM_MARKS.search(line) and KEEP not in line]


def main(argv: list[str]) -> int:
    check = "--check" in argv
    bad = 0
    for rel in FILES:
        path = ROOT / rel
        if not path.exists():
            continue
        text = path.read_text(encoding="utf-8")
        new = rewrite(text)
        if check:
            for n in leftovers(text):
                print(f"{rel}:{n}: still points at {UPSTREAM}; run `make fork-identity` or end the line with {KEEP}")
                bad += 1
        elif new != text:
            path.write_text(new, encoding="utf-8")
            print(f"updated {rel}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
