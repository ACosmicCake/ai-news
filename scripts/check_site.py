"""Checks what the news job wrote before it is published. The workflow runs this after every update: if a check
fails, nothing is published (the site keeps the last good version) and the run fails, so GitHub emails you.

  python scripts/check_site.py          check docs/
"""
import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DOCS = ROOT / "docs"
problems = []


def load(name):
    p = DOCS / name
    if not p.exists():
        problems.append(f"{name} is missing")
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except ValueError as e:
        problems.append(f"{name} is not valid JSON: {e}")
        return {}


def need(ok, what):
    if not ok:
        problems.append(what)


feed = load("feed.json")
items = feed.get("items") or []
need(len(items) >= 30, f"feed.json has only {len(items)} stories (at least 30 expected)")
need(all(isinstance(i, dict) and i.get("id") and i.get("t") and i.get("u") for i in items),
     "feed.json has stories without an id, headline or link")

fr = load("frontier.json")
models = fr.get("models") or []
need(len(models) >= 3, f"frontier.json has only {len(models)} models (at least 3 expected)")
posts = sum(len(m.get("posts") or []) for m in models)
need(posts >= 20, f"frontier.json has only {posts} posts from people across all models (at least 20 expected)")
need(all(m.get("k") and m.get("n") for m in models), "frontier.json has models without a key or name")
need(isinstance(fr.get("fields"), list), "frontier.json has no 'fields' (What AI is solving)")

voices = load("voices.json")
need(len(voices.get("takes") or []) >= 10, f"voices.json has only {len(voices.get('takes') or [])} takes")
for name in ("reddit_found.json", "x_found.json"):
    load(name)

today = load("today.json")
events = today.get("events") or []
need(len(events) >= 5, f"today.json has only {len(events)} events (at least 5 expected)")
need(all(e.get("id") and e.get("t") and e.get("lead") in (today.get("posts") or {}) for e in events),
     "today.json has events without an id, headline or leading post")

# the page's script must at least parse
html = (DOCS / "index.html").read_text(encoding="utf-8")
scripts = re.findall(r"<script>(.*?)</script>", html, re.S)
need(bool(scripts), "index.html has no script")
node = shutil.which("node")
if scripts and node:
    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as f:
        f.write(scripts[-1])
    r = subprocess.run([node, "--check", f.name], capture_output=True, text=True)
    need(r.returncode == 0, f"index.html's script does not parse: {r.stderr.strip()[:400]}")
    Path(f.name).unlink(missing_ok=True)

if problems:
    print("Site check failed; nothing is published this run:")
    for p in problems:
        print(" -", p)
    sys.exit(1)
for name in today.get("missed") or []:  # not a reason to stop: it says what the grouping or the ranking may have lost
    print(f"::warning::Big on two or more sites but not on Today: {name}")
print(f"Site check passed: {len(items)} stories, {sum(e['rank'] >= today['bar'] for e in events)} events on Today, {len(models)} frontier models with {posts} posts, "
      f"{sum(len(f.get('items') or []) for f in fr.get('fields') or [])} results in What AI is solving, "
      f"{len(voices.get('takes') or [])} takes.")
