#!/usr/bin/env python3
"""Collect AI news from free sources, have an AI model sort and summarise it,
and write docs/feed.json for the website.

Environment:
  AI_API_KEY   API key for the model service (the OPENCODE_API_KEY secret).
  AI_MODEL     Model id. Default: deepseek-v4.1-flash (OpenCode Zen).
  AI_API_BASE  OpenAI-compatible base URL. Default: https://opencode.ai/zen/v1
"""
import hashlib
import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urljoin, urlsplit, urlunsplit

import feedparser
import requests
from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parent.parent
CONFIG = Path(os.environ.get("SOURCES_PATH", ROOT / "config" / "sources.json"))
FEED = Path(os.environ.get("FEED_PATH", ROOT / "docs" / "feed.json"))
STATE = Path(os.environ.get("STATE_PATH", ROOT / "data" / "state.json"))

API_BASE = (os.environ.get("AI_API_BASE") or "https://opencode.ai/zen/v1").rstrip("/")
API_KEY = os.environ.get("AI_API_KEY", "")
MODEL = os.environ.get("AI_MODEL") or "deepseek-v4.1-flash"

CATS = ["models", "research", "industry", "opensource", "robotics", "people", "uses"]
WINDOW_DAYS = 4          # how far back to look for new stories (runs are ~3 days apart)
KEEP_DAYS = 30           # how long stories stay on the site
MAX_ITEMS = 500          # cap on stories kept in feed.json
MAX_CANDIDATES = 320     # cap on new stories sent to the model per run
BATCH = 20               # stories per model call
MAX_PAGE_FETCHES = 120   # article pages opened per run (preview images, videos, benchmarks)
PARALLEL = int(os.environ.get("AI_PARALLEL") or 4)  # model requests at the same time
TIME_BUDGET = 25 * 60    # seconds; after this no new batches start (the job limit is 45 min)
START = time.monotonic()
# RUN_MODE: "normal" (default); "images" adds preview images to stories already on the site;
# "collect" saves new stories to data/pending.json without
# using the model; "apply" publishes data/pending.json using write-ups in data/verdicts.json.
MODE = os.environ.get("RUN_MODE") or "normal"
PENDING = STATE.parent / "pending.json"
VERDICTS = STATE.parent / "verdicts.json"

UTC = timezone.utc
NOW = datetime.now(UTC)
HTTP = requests.Session()
HTTP.headers["User-Agent"] = "Mozilla/5.0 (compatible; ai-news-feed/1.0)"
HTTP.headers["Accept-Language"] = "en-US,en;q=0.8"

AI_RE = re.compile(
    r"\b(AI|A\.I\.|AGI|LLMs?|GPT[\w.-]*|ChatGPT|Claude|Gemini|Llama|DeepSeek|Qwen|Mistral|Grok|"
    r"OpenAI|Anthropic|DeepMind|Hugging ?Face|agents?|agentic|robots?|robotics|humanoids?|neural|"
    r"transformers?|diffusion|machine learning|ML|inference|fine-?tun\w*|prompt\w*|embeddings?|"
    r"Copilot|Cursor|vibe.cod\w*|MCP|Ollama|Stable Diffusion|Sora|Veo|Midjourney|chatbots?)\b",
    re.I,
)
YT_RE = re.compile(r"(?:youtube(?:-nocookie)?\.com/(?:embed/|watch\?v=|shorts/|live/)|youtu\.be/)([\w-]{11})")
TWEET_RE = re.compile(r"https?://(?:www\.)?(?:x|twitter)\.com/(\w{1,15})/status/(\d{5,25})")

status = {}  # source name -> "ok: n" or "failed: reason"


def log(*a):
    print(*a, flush=True)


def elapsed():
    m, sec = divmod(int(time.monotonic() - START), 60)
    return f"{m}m {sec:02d}s"


# ---------------------------------------------------------------- helpers

def norm_url(u):
    try:
        p = urlsplit(u.strip())
        host = p.netloc.lower().removeprefix("www.")
        path = p.path.rstrip("/")
        # keep the query only where it identifies the page (YouTube, HN)
        q = p.query if host in ("youtube.com", "news.ycombinator.com") else ""
        return urlunsplit(("https", host, path, q, ""))
    except ValueError:
        return u


def item_id(url):
    return hashlib.sha1(norm_url(url).encode()).hexdigest()[:12]


def text_of(html_str, limit=700):
    if not html_str:
        return ""
    t = BeautifulSoup(html_str, "html.parser").get_text(" ", strip=True)
    return re.sub(r"\s+", " ", t)[:limit]


def parse_time(s):
    if not s:
        return None
    try:
        d = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=UTC)
    except ValueError:
        return None


def get(url, name, **kw):
    try:
        r = HTTP.get(url, timeout=kw.pop("timeout", 25), **kw)
        if r.status_code >= 400:
            status[name] = f"failed: HTTP {r.status_code}"
            return None
        return r
    except requests.RequestException as e:
        status[name] = f"failed: {type(e).__name__}"
        return None


def ok(name, n):
    status[name] = f"ok: {n} new"


def cand(url, title, text, source, hint, date, **extra):
    return {"url": url, "title": title.strip()[:300], "text": text, "source": source,
            "hint": hint, "date": date, **extra}


# ---------------------------------------------------------------- sources

def from_feed(cfg, since):
    name = cfg["name"]
    r = get(cfg["url"], name)
    if r is None:
        return []
    parsed = feedparser.parse(r.content)
    if not parsed.entries:
        status[name] = "failed: no entries"
        return []
    out = []
    for e in parsed.entries[:15]:
        t = e.get("published_parsed") or e.get("updated_parsed")
        link = e.get("link")
        if not t or not link or not e.get("title"):
            continue
        d = datetime(*t[:6], tzinfo=UTC)
        if d < since:
            continue
        body = e.get("summary") or ""
        if e.get("content"):
            body = e["content"][0].get("value") or body
        yt = e.get("yt_videoid")
        if not yt:
            m = YT_RE.search(body)
            yt = m.group(1) if m else None
        out.append(cand(link, e.title, text_of(body), name, cfg.get("hint", ""), d,
                        author=cfg.get("author"), yt=yt, img=None if yt else feed_image(e, body, link)))
    ok(name, len(out))
    return out


IMG_RE = re.compile(r'<img[^>]+src="(https://[^"]+)"', re.I)


def clean_img(u, base=None):
    """A usable https image address, or None (skips tracking pixels and icons)."""
    if not u:
        return None
    u = urljoin(base, u.strip()) if base else u.strip()
    if not u.startswith("https://") or len(u) > 600:
        return None
    low = u.lower()
    if any(k in low for k in ("pixel", "spacer", "feedburner", "gravatar", "favicon", "logo", ".svg", "1x1")):
        return None
    return u


def feed_image(e, body, link):
    for key in ("media_thumbnail", "media_content"):
        for m in e.get(key) or []:
            if m.get("url") and (m.get("medium") in (None, "image") or "image" in (m.get("type") or "")):
                u = clean_img(m["url"], link)
                if u:
                    return u
    for enc in e.get("enclosures") or []:
        if "image" in (enc.get("type") or ""):
            u = clean_img(enc.get("href") or enc.get("url"), link)
            if u:
                return u
    for m in IMG_RE.finditer(body or ""):
        u = clean_img(m.group(1))
        if u:
            return u
    return None


def github_releases(repo, since):
    cfg = {"name": f"GitHub · {repo}", "url": f"https://github.com/{repo}/releases.atom", "hint": "opensource"}
    items = from_feed(cfg, since)[:2]
    for i in items:
        if repo.split("/")[1].lower() not in i["title"].lower():
            i["title"] = f"{repo}: {i['title']}"
    return items


def youtube(cfg, since, cache):
    handle = cfg["handle"]
    name = f"YouTube · @{handle}"
    cid = cache.get(handle)
    if not cid:
        r = get(f"https://www.youtube.com/@{handle}", name, cookies={"CONSENT": "YES+1"})
        if r is None:
            return []
        m = re.search(r'"externalId":"(UC[\w-]{22})"', r.text) or re.search(r"/channel/(UC[\w-]{22})", r.text)
        if not m:
            status[name] = "failed: channel not found"
            return []
        cid = cache[handle] = m.group(1)
    return from_feed({"name": name, "url": f"https://www.youtube.com/feeds/videos.xml?channel_id={cid}",
                      "hint": cfg.get("hint", "")}, since)


def bluesky(handle, since):
    name = f"Bluesky · {handle}"
    r = get("https://public.api.bsky.app/xrpc/app.bsky.feed.getAuthorFeed", name,
            params={"actor": handle, "limit": 30, "filter": "posts_no_replies"})
    if r is None:
        return []
    out = []
    for it in r.json().get("feed", []):
        if it.get("reason"):  # a repost
            continue
        post = it.get("post", {})
        rec = post.get("record", {})
        text = (rec.get("text") or "").strip()
        d = parse_time(rec.get("createdAt"))
        if len(text) < 60 or not d or d < since:
            continue
        author = post.get("author", {})
        rkey = post.get("uri", "").rsplit("/", 1)[-1]
        url = f"https://bsky.app/profile/{author.get('handle', handle)}/post/{rkey}"
        embed = post.get("embed") or {}
        ext = embed.get("external") or {}
        pics = embed.get("images") or (embed.get("media") or {}).get("images") or []
        img = clean_img((pics[0].get("thumb") if pics else None) or ext.get("thumb"))
        link_note = f" [Linked: {ext.get('title', '')} {ext.get('uri', '')}]" if ext else ""
        m = YT_RE.search(ext.get("uri", "") + " " + text)
        out.append(cand(url, text[:120], text + link_note, "Bluesky", "people", d,
                        author=author.get("displayName") or handle, quote=text[:600],
                        yt=m.group(1) if m else None, img=img))
    ok(name, len(out))
    return out


def hacker_news(cfg, since):
    name = "Hacker News"
    r = get("https://hn.algolia.com/api/v1/search_by_date", name, params={
        "tags": "story", "hitsPerPage": 200,
        "numericFilters": f"created_at_i>{int(since.timestamp())},points>{cfg.get('min_points', 100)}"})
    if r is None:
        return []
    out = []
    for h in r.json().get("hits", []):
        title = h.get("title") or ""
        if not AI_RE.search(title):
            continue
        hn = f"https://news.ycombinator.com/item?id={h['objectID']}"
        url = h.get("url") or hn
        hint = "uses" if title.lower().startswith("show hn") else ""
        m = YT_RE.search(url)
        text = f"{h.get('points', 0)} points, {h.get('num_comments', 0)} comments on Hacker News. " + text_of(h.get("story_text"), 400)
        out.append(cand(url, title, text, "Hacker News", hint, parse_time(h.get("created_at")) or NOW, hn=hn,
                        yt=m.group(1) if m else None))
    ok(name, len(out))
    return out


def hf_papers(cfg, since):
    name = "Hugging Face papers"
    r = get("https://huggingface.co/api/daily_papers", name, params={"limit": 100})
    if r is None:
        return []
    rows = []
    for p in r.json():
        paper = p.get("paper", p)
        pid, title = paper.get("id"), paper.get("title") or p.get("title")
        d = parse_time(p.get("publishedAt") or paper.get("publishedAt")) or NOW
        up = paper.get("upvotes") or 0
        if pid and title and up >= cfg.get("paper_min_upvotes", 15) and d >= since:
            rows.append((up, cand(f"https://huggingface.co/papers/{pid}", title,
                                  f"{up} upvotes on Hugging Face Daily Papers. " + (paper.get("summary") or "")[:600],
                                  "Hugging Face papers", "research", d)))
    rows.sort(key=lambda x: -x[0])
    out = [c for _, c in rows[: cfg.get("papers", 12)]]
    ok(name, len(out))
    return out


def hf_trending(cfg):
    name = "Hugging Face trending models"
    r = get("https://huggingface.co/api/models", name,
            params={"sort": "trendingScore", "direction": -1, "limit": 40})
    if r is None:
        return []
    out = []
    for m in r.json():
        mid = m.get("id") or m.get("modelId")
        d = parse_time(m.get("createdAt"))
        if not mid or not d or d < NOW - timedelta(days=10):
            continue
        out.append(cand(f"https://huggingface.co/{mid}", f"{mid} is trending on Hugging Face",
                        f"New model on Hugging Face. Task: {m.get('pipeline_tag') or 'unknown'}. "
                        f"Likes: {m.get('likes', 0)}. Downloads: {m.get('downloads', 0)}.",
                        "Hugging Face", "models", d))
        if len(out) >= cfg.get("trending_models", 12):
            break
    ok(name, len(out))
    return out


def collect(cfg, state, since):
    """Read every source, several at a time."""
    yt_cache = state.setdefault("yt", {})
    jobs = [lambda f=f: from_feed(f, since) for f in cfg.get("feeds", [])]
    jobs += [lambda r=r: github_releases(r, since) for r in cfg.get("github_releases", [])]
    jobs += [lambda y=y: youtube(y, since, yt_cache) for y in cfg.get("youtube", [])]
    jobs += [lambda h=h: bluesky(h, since) for h in cfg.get("bluesky", [])]
    if "hacker_news" in cfg:
        jobs.append(lambda: hacker_news(cfg["hacker_news"], since))
    if "hugging_face" in cfg:
        jobs.append(lambda: hf_papers(cfg["hugging_face"], since))
        jobs.append(lambda: hf_trending(cfg["hugging_face"]))
    found = []
    with ThreadPoolExecutor(max_workers=12) as pool:
        for result in pool.map(safely, jobs):
            found += result
    return found


def safely(job):
    try:
        return job()
    except Exception as e:  # one broken source must not stop the run
        log(f"  source error: {type(e).__name__}: {e}")
        return []


# ---------------------------------------------------------------- model

def chat(system, user, max_tokens=6000):
    if os.environ.get("AI_FAKE"):  # offline testing
        return fake_chat(user)
    body = {"model": MODEL, "max_tokens": max_tokens, "temperature": 0.2,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
    for attempt in range(5):
        try:
            r = HTTP.post(f"{API_BASE}/chat/completions", json=body, timeout=150,
                          headers={"Authorization": f"Bearer {API_KEY}"})
        except requests.RequestException as e:
            log(f"  model request error: {e}; retrying")
            time.sleep(10 * (attempt + 1))
            continue
        if r.status_code in (429, 500, 502, 503, 504):
            wait = min(90, 10 * 2 ** attempt)
            log(f"  model busy (HTTP {r.status_code}); waiting {wait}s")
            time.sleep(wait)
            continue
        if r.status_code >= 400:
            raise RuntimeError(f"Model API error {r.status_code}: {r.text[:400]}")
        msg = r.json()["choices"][0]["message"]
        return msg.get("content") or ""
    raise RuntimeError("Model API kept failing")


def parse_json(text):
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S)
    a, b = text.find("{"), text.rfind("}")
    if a < 0 or b < a:
        raise ValueError("no JSON object in reply")
    return json.loads(text[a: b + 1])


def check_model():
    if os.environ.get("AI_FAKE"):
        return
    if not API_KEY:
        sys.exit("Missing API key: add the OPENCODE_API_KEY secret in the repository settings.")
    try:
        r = HTTP.get(f"{API_BASE}/models", headers={"Authorization": f"Bearer {API_KEY}"}, timeout=30)
        ids = [m.get("id") for m in r.json().get("data", [])] if r.ok else []
    except (requests.RequestException, ValueError):
        ids = []
    if ids and MODEL not in ids:
        sys.exit(f"Model '{MODEL}' is not offered. Models right now: {', '.join(i for i in ids if i)}. "
                 f"Set the AI_MODEL repository variable to one of these.")
    log(f"Using model {MODEL} at {API_BASE}")


SORT_PROMPT = """You are the editor of a personal AI news feed. You receive candidate stories as JSON.
For each candidate, decide whether it belongs in the feed and write it up.

Sections:
- models: a new AI model or major model version announced or released (language, image, video, audio, open-weight).
- research: research papers and scientific results.
- industry: companies, product and feature launches, funding, acquisitions, chips and compute, policy, regulation, lawsuits.
- opensource: open-source projects, developer tools, frameworks, libraries, SDK and app releases.
- robotics: robots, humanoids, self-driving, embodied AI.
- people: commentary, opinions or announcements by a known AI figure themselves, and interviews, podcasts and talks
  with AI leaders (for example Demis Hassabis, Dario Amodei, Sam Altman). Keep interviews with major AI leaders.
- uses: how people actually use AI: things people built, workflows, case studies, usage surveys, viral uses.

Rules:
- keep=false for anything not about AI or robotics, minor items (bug-fix-only releases, listicles, ads, deals, job posts), and low-substance social posts.
- If two candidates cover the same event, keep the one with the better source and set keep=false on the other.
- Taste: like a well-run r/singularity or r/accelerate, but trustworthy. Favor the pace of AI progress: capability jumps,
  striking demos, benchmark records, forecasts and AGI timelines from credible people, and big-picture impact.
  Keep rumors, unsourced leaks, hype and engagement bait out (keep=false), and rank evidence-backed stories higher.
- The "hint" is the section the source usually belongs to; override it when the story fits another section better.
- importance: 1 to 5. Use the whole scale.
  5 = major news anyone following AI should know: a flagship model or product launch from a leading lab (OpenAI, Google,
      Anthropic, Meta, xAI, DeepSeek, Qwen, Mistral), a record-breaking result, a huge deal or a landmark ruling.
  4 = important news in its area. 3 = worth reading. 2 = niche. 1 = barely notable.
- title: a clear factual headline of at most 90 characters. For people posts, say who and the topic, like "Ethan Mollick on AI tutors".
- summary: 1 or 2 plain sentences: what happened and why it matters. Use only the given text; never invent details or numbers. No hype words.
- Write titles and summaries in English, even when the source is in another language.
- is_release: true only if the story announces a specific new model whose page probably lists benchmark results.

Reply with only JSON:
{"items": [{"id": "...", "keep": true, "section": "models", "importance": 3, "title": "...", "summary": "...", "is_release": false}]}"""

BENCH_PROMPT = """From the announcement text below, extract the benchmark results reported for the new model, and a few key facts.
Only use numbers and facts that appear in the text. Do not guess.
- benchmarks: at most 8, best-known benchmarks first. "value" exactly as written (for example "78.2%" or "1450"). "pct" is the number if the value is a percentage, otherwise null. "compare" is an optional short comparison stated in the text (for example "GPT-5: 74.1%"), or "".
- facts: at most 4 short facts of at most 60 characters each: context window, price, sizes, where it is available.
- Write benchmark names and facts in English, even when the text is in another language.
Reply with only JSON: {"benchmarks": [{"name": "", "value": "", "pct": null, "compare": ""}], "facts": [""]}
If there are none, reply {"benchmarks": [], "facts": []}."""


DEDUP_PROMPT = """You receive news stories as JSON. Some describe the same event (the same release, deal,
paper or announcement), often from different sources. Group the stories that describe the same event.
Only group stories that are clearly about the same event, not just the same company or topic.
Reply with only JSON: {"groups": [["id1", "id2"], ["id3", "id4", "id5"]]}. Leave out stories that have no duplicate.
If there are no duplicates, reply {"groups": []}."""


def drop_duplicates(kept, recent):
    """Ask the model once which stories repeat each other, across batches and recent runs.
    Within a group, an older story already on the site wins; otherwise the most important one."""
    if not kept:
        return kept
    rows = [{"id": c["id"], "title": v.get("title") or c["title"], "source": c["source"]} for c, v in kept]
    rows += [{"id": i["id"], "title": i["t"], "source": i["src"]} for i in recent]
    try:
        groups = parse_json(chat(DEDUP_PROMPT, json.dumps(rows, ensure_ascii=False), max_tokens=12000)).get("groups", [])
    except (RuntimeError, ValueError) as e:
        log(f"  duplicate check failed: {e}")
        return kept
    old = {i["id"] for i in recent}
    rank = {c["id"]: (int(v.get("importance") or 2), -n) for n, (c, v) in enumerate(kept)}
    drop = set()
    for g in groups:
        g = [x for x in g if x in rank or x in old] if isinstance(g, list) else []
        if len(g) < 2:
            continue
        winner = next((x for x in g if x in old), None) or max((x for x in g if x in rank), key=rank.get)
        drop |= {x for x in g if x != winner and x in rank}
    log(f"  dropped {len(drop)} duplicate stories ({elapsed()})")
    return [(c, v) for c, v in kept if c["id"] not in drop]


def sort_batch(batch):
    payload = [{"id": c["id"], "source": c["source"], "hint": c["hint"], "title": c["title"],
                "text": c["text"][:700]} for c in batch]
    reply = parse_json(chat(SORT_PROMPT, json.dumps(payload, ensure_ascii=False)))
    return {r.get("id"): r for r in reply.get("items", []) if isinstance(r, dict)}


def page_info(url):
    """Open an article page: text for benchmarks, embedded video and posts."""
    try:
        r = HTTP.get(url, timeout=20)
        if not r.ok or "html" not in r.headers.get("content-type", ""):
            return None
    except requests.RequestException:
        return None
    html_str = r.text[:3_000_000]
    soup = BeautifulSoup(html_str, "html.parser")
    img = None
    for attrs in ({"property": "og:image"}, {"name": "og:image"}, {"name": "twitter:image"}, {"property": "twitter:image"}):
        meta = soup.find("meta", attrs=attrs)
        img = clean_img(meta.get("content") if meta else None, getattr(r, "url", url))
        if img:
            break
    for tag in soup(["script", "style", "nav", "footer", "header", "aside", "form"]):
        tag.decompose()
    main = soup.find("article") or soup.find("main") or soup.body or soup
    text = re.sub(r"\s+", " ", main.get_text(" ", strip=True))
    yt = YT_RE.search(html_str)
    tw = TWEET_RE.search(html_str)
    return {"text": text[:20000], "yt": yt.group(1) if yt else None, "img": img,
            "tweet": f"https://x.com/{tw.group(1)}/status/{tw.group(2)}" if tw else None}


def benchmarks(text):
    data = parse_json(chat(BENCH_PROMPT, text[:18000], max_tokens=8000))
    bench = []
    for b in data.get("benchmarks", [])[:8]:
        name, value = str(b.get("name", "")).strip()[:70], str(b.get("value", "")).strip()[:20]
        num = re.search(r"\d+(?:\.\d+)?", value)
        if not name or not num or num.group(0) not in text:  # keep only numbers found on the page
            continue
        pct = b.get("pct")
        pct = float(pct) if isinstance(pct, (int, float)) and 0 <= pct <= 100 else None
        bench.append({"name": name, "value": value, "pct": pct, "vs": str(b.get("compare") or "")[:70]})
    facts = [str(f).strip()[:70] for f in data.get("facts", [])[:4] if str(f).strip()]
    return bench, facts


# ---------------------------------------------------------------- main

def load(path, default):
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, ValueError):
        return default


def main():
    if MODE == "normal":
        check_model()
    log(f"Mode: {MODE}")
    cfg = load(CONFIG, {})
    state = load(STATE, {"seen": {}, "yt": {}})
    feed = load(FEED, {"items": []})
    seen = state.setdefault("seen", {})

    if MODE == "images":
        need = [i for i in feed["items"] if not i.get("img") and not i.get("yt")
                and not any(h in i["u"] for h in ("news.ycombinator.com", "bsky.app", "youtube.com"))]

        def add_img(i):
            info = page_info(i["u"])
            if info and info["img"]:
                i["img"] = info["img"]
            if info and info["yt"] and not i.get("yt"):
                i["yt"] = info["yt"]
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(add_img, need))
        FEED.write_text(json.dumps(feed, ensure_ascii=False, separators=(",", ":")))
        log(f"Added preview images to {sum(1 for i in need if i.get('img'))} of {len(need)} stories ({elapsed()})")
        return

    if MODE == "apply":
        found = load(PENDING, [])
        for c in found:
            c["date"] = parse_time(c["date"]) or NOW
        status.update(feed.get("sources") or {})
    else:
        found = collect(cfg, state, NOW - timedelta(days=WINDOW_DAYS))
        log(f"Read {len(status)} sources ({elapsed()})")

    have = {i["id"] for i in feed["items"]}
    fresh, ids = [], set()
    for c in sorted(found, key=lambda c: c["date"], reverse=True):
        c["id"] = item_id(c["url"])
        if c["id"] in seen or c["id"] in have or c["id"] in ids:
            continue
        ids.add(c["id"])
        fresh.append(c)
    fresh = fresh[:MAX_CANDIDATES]
    log(f"{len(found)} stories found, {len(fresh)} new to review")

    if MODE == "collect":
        PENDING.parent.mkdir(parents=True, exist_ok=True)
        PENDING.write_text(json.dumps([{**c, "date": c["date"].isoformat()} for c in fresh],
                                      ensure_ascii=False, indent=1))
        feed["sources"] = dict(sorted(status.items()))
        FEED.write_text(json.dumps(feed, ensure_ascii=False, separators=(",", ":")))
        STATE.write_text(json.dumps(state, indent=0))
        log(f"Saved {len(fresh)} stories to {PENDING.name} for review")
        return

    # Ask the model about several batches at once; stop starting new ones when time runs
    # short, so the run always saves what it has. Unreviewed stories wait for the next run.
    batches = [fresh[n: n + BATCH] for n in range(0, len(fresh), BATCH)]
    kept, done, give_up = [], 0, []
    given = load(VERDICTS, {}) if MODE == "apply" else {}

    def review(batch):
        if MODE == "apply":
            return batch, {c["id"]: given[c["id"]] for c in batch if c["id"] in given}, None
        if give_up:
            return batch, None, "skipped: the model is refusing requests, left for the next run"
        if time.monotonic() - START > TIME_BUDGET:
            return batch, None, "skipped: out of time, left for the next run"
        try:
            return batch, sort_batch(batch), None
        except (RuntimeError, ValueError, KeyError) as e:
            if "kept failing" in str(e) or "Model API error" in str(e):
                give_up.append(True)  # don't spend the whole run waiting on a refusing model
            return batch, None, f"failed: {e}"

    with ThreadPoolExecutor(max_workers=PARALLEL) as pool:
        for batch, verdicts, err in pool.map(review, batches):
            done += 1
            if err:
                log(f"  batch {done}/{len(batches)} {err}")
                continue
            for c in batch:
                v = verdicts.get(c["id"])
                if not v:
                    continue  # not answered: try again next run
                seen[c["id"]] = int(NOW.timestamp())
                if v.get("keep") and v.get("section") in CATS:
                    kept.append((c, v))
            log(f"  batch {done}/{len(batches)} reviewed; {len(kept)} kept so far ({elapsed()})")

    if MODE == "normal":
        recent_cut = (NOW - timedelta(days=WINDOW_DAYS)).isoformat()
        kept = drop_duplicates(kept, [i for i in feed["items"] if i["d"] >= recent_cut][:150])

    def build(cv):
        c, v = cv
        sec = v["section"]
        item = {
            "id": c["id"], "t": str(v.get("title") or c["title"])[:140], "s": str(v.get("summary") or "")[:500],
            "src": c["source"], "u": c["url"], "d": c["date"].isoformat(timespec="minutes"),
            "c": sec, "imp": max(1, min(5, int(v.get("importance") or 2))), "a": NOW.isoformat(timespec="minutes"),
        }
        for k_in, k_out in (("author", "au"), ("quote", "q"), ("yt", "yt"), ("hn", "hn"), ("img", "img")):
            if c.get(k_in):
                item[k_out] = c[k_in]
        return item

    def wants_page(cv):
        c, v = cv
        if any(h in c["url"] for h in ("news.ycombinator.com", "bsky.app", "youtube.com")):
            return False
        return v["section"] in ("models", "robotics", "uses") or v.get("is_release") or not (c.get("img") or c.get("yt"))

    def enrich(cv):
        c, v = cv
        item = build(cv)
        if time.monotonic() - START > TIME_BUDGET + 300:
            return item
        info = page_info(c["url"])
        if info:
            if info["yt"] and not item.get("yt"):
                item["yt"] = info["yt"]
            if info["tweet"]:
                item["tw"] = info["tweet"]
            if info["img"] and not item.get("img") and not item.get("yt"):
                item["img"] = info["img"]
            if v.get("is_release") and MODE == "normal" and len(info["text"]) > 500:
                try:
                    bench, facts = benchmarks(info["text"])
                    if bench:
                        item["bench"] = bench
                    if facts:
                        item["facts"] = facts
                except (RuntimeError, ValueError) as e:
                    log(f"  benchmarks failed for {c['url']}: {e}")
        return item

    to_open = [cv for cv in kept if wants_page(cv)][:MAX_PAGE_FETCHES]
    opened = {cv[0]["id"] for cv in to_open}
    with ThreadPoolExecutor(max_workers=max(PARALLEL, 8)) as pool:
        new_items = list(pool.map(enrich, to_open))
    new_items += [build(cv) for cv in kept if cv[0]["id"] not in opened]
    log(f"Opened {len(to_open)} article pages ({elapsed()})")

    cut = (NOW - timedelta(days=KEEP_DAYS)).isoformat()
    items = [i for i in new_items + feed["items"] if i["d"] >= cut]
    items.sort(key=lambda i: i["d"], reverse=True)
    feed = {
        "generated": NOW.isoformat(timespec="minutes"),
        "model": MODEL,
        "items": items[:MAX_ITEMS],
        "sources": dict(sorted(status.items())),
    }
    old = int((NOW - timedelta(days=KEEP_DAYS + 10)).timestamp())
    state["seen"] = {k: t for k, t in seen.items() if t >= old}
    state["last_run"] = feed["generated"]

    FEED.parent.mkdir(parents=True, exist_ok=True)
    STATE.parent.mkdir(parents=True, exist_ok=True)
    FEED.write_text(json.dumps(feed, ensure_ascii=False, separators=(",", ":")))
    STATE.write_text(json.dumps(state, indent=0))
    if MODE == "apply":
        PENDING.unlink(missing_ok=True)
        VERDICTS.unlink(missing_ok=True)
    failed = [k for k, s in status.items() if s.startswith("failed")]
    log(f"Added {len(new_items)} stories; {len(feed['items'])} on the site. "
        f"{len(status) - len(failed)} sources ok, {len(failed)} failed: {', '.join(failed) or 'none'}")


# ---------------------------------------------------------------- offline test helper

def fake_chat(user):
    if user.lstrip().startswith("["):
        rows = json.loads(user)
        if rows and "hint" not in rows[0]:
            return json.dumps({"groups": []})
        return json.dumps({"items": [{"id": r["id"], "keep": True, "section": r["hint"] or "industry",
                                      "importance": 3, "title": r["title"][:90],
                                      "summary": "Test summary.", "is_release": r["hint"] == "models"} for r in rows]})
    return json.dumps({"benchmarks": [], "facts": []})


if __name__ == "__main__":
    main()
