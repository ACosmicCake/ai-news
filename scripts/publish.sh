#!/usr/bin/env bash
# Checks what the news job wrote and publishes it. If something is broken, nothing is published (the site keeps its
# last good version) and this fails, so GitHub emails you.
if ! python scripts/check_site.py; then
  git checkout -- docs data
  git clean -fdq docs data
  exit 1
fi
set -e
git config user.name "github-actions[bot]"
git config user.email "41898283+github-actions[bot]@users.noreply.github.com"
mkdir -p docs/charts && touch docs/charts/.nojekyll
git add -A docs/*.json docs/charts data/
git diff --cached --quiet || { git commit -qm "Update AI news feed"; git pull -q --rebase origin main; git push -q; }
