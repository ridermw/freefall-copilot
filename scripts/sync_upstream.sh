#!/bin/sh
# Fork only: merge upstream Freefall's main into a sync branch and open a PR.
#
#   make sync-upstream
#
# upstream main ──merge (never rebase)──> sync/upstream-<date> ──> fork identity
#   ──> --check ──> push ──> PR to ridermw/freefall-copilot main (merge commit)
#
# Pushed and opened by you, so CI and the Copilot review run on the PR (a PR
# opened by a workflow's own token would start no CI). On a merge conflict it
# stops and leaves the branch for you; see CONTRIBUTING.md, "Fork: syncing
# upstream".
set -eu

UPSTREAM_URL='https://github.com/walidboulanouar/freefall'
FORK='ridermw/freefall-copilot'

say() { printf '%s\n' "$*"; }
fail() {
  printf 'error: %s\n' "$*" >&2
  exit 1
}

git diff --quiet && git diff --cached --quiet || fail "commit or stash your changes first"
git fetch --quiet origin main
git fetch --quiet "$UPSTREAM_URL" main
up=$(git rev-parse FETCH_HEAD)
behind=$(git rev-list --count "origin/main..$up")
if [ "$behind" = 0 ]; then
  say "origin/main already has upstream main ($(git rev-parse --short "$up"))."
  exit 0
fi

branch="sync/upstream-$(date -u +%Y-%m-%d)-$(git rev-parse --short "$up")"
git switch --quiet -c "$branch" origin/main
if ! git merge --no-ff --no-edit -m "Merge upstream walidboulanouar/freefall main ($(git rev-parse --short "$up"))" "$up"; then
  say ""
  say "Merge conflicts on $branch. Resolve them (CONTRIBUTING.md, \"Fork: syncing upstream\") and commit, then:"
  say "  python3 scripts/fork_identity.py && git commit -am 'Fork identity after the upstream merge' (if it changed files)"
  say "  python3 scripts/fork_identity.py --check && make ci, then push and open the PR."
  exit 1
fi
python3 scripts/fork_identity.py
if ! git diff --quiet; then
  git commit --quiet -am "Fork identity after the upstream merge"
fi
python3 scripts/fork_identity.py --check
git push --quiet -u origin "$branch"
gh pr create --repo "$FORK" --base main --head "$branch" \
  --title "Sync upstream Freefall ($behind commits, $(git rev-parse --short "$up"))" \
  --body "Merges upstream walidboulanouar/freefall main ($behind new commits) and re-applies the fork identity (\`make fork-identity\`). Merge with a merge commit, never squash or rebase, so upstream history stays intact. Made by \`make sync-upstream\`."
