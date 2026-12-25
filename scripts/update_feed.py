#!/usr/bin/env python3
"""Collect AI news from free sources, have an AI model sort and summarise it,
and write docs/feed.json for the website.

Environment:
  AI_API_KEY   API key for the model service (the OPENCODE_API_KEY secret).
  AI_MODEL     Model id. Default: deepseek-v4.1-flash (OpenCode Zen).
  AI_API_BASE  OpenAI-compatible base URL. Default: https://opencode.ai/zen/v1
"""
import base64
import hashlib
import html
import io
import json
import math
import os
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote, unquote, urljoin, urlsplit, urlunsplit

import feedparser
import requests
from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parent.parent
CONFIG = Path(os.environ.get("SOURCES_PATH", ROOT / "config" / "sources.json"))
FEED = Path(os.environ.get("FEED_PATH", ROOT / "docs" / "feed.json"))
STATE = Path(os.environ.get("STATE_PATH", ROOT / "data" / "state.json"))

# With an OPENROUTER_API_KEY the job uses OpenRouter, and by default its best free model (an id ending in ':free').
# Free models allow 20 requests a minute and 1000 a day (with at least 10 credits bought; 50 without), so on a free
# model the job keeps to one call every AI_MIN_GAP seconds and at most AI_MAX_CALLS calls per run (four write-up runs
# a day). Calls go to the most important stories first; what is left waits for the next run, already on the site.
OPENROUTER = "https://openrouter.ai/api/v1"
API_KEY = os.environ.get("OPENROUTER_API_KEY") or os.environ.get("AI_API_KEY", "")
API_BASE = (os.environ.get("AI_API_BASE") or (OPENROUTER if os.environ.get("OPENROUTER_API_KEY") else "https://opencode.ai/zen/v1")).rstrip("/")
MODEL = os.environ.get("AI_MODEL") or ("" if "openrouter.ai" in API_BASE else "deepseek-v4.1-flash")
CALLS = {"n": 0, "max": 0, "gap": 0.0, "last": 0.0, "out": ""}
CALL_LOCK = threading.Lock()

CATS = ["models", "research", "industry", "opensource", "robotics", "people", "uses"]
MODALITIES = ["text", "image", "video", "audio", "robotics", "3d"]
WINDOW_DAYS = 4          # how far back to look for new stories (runs are ~3 days apart)
KEEP_DAYS = 30           # how long stories stay on the site
MAX_ITEMS = 500          # cap on stories kept in feed.json
MAX_CANDIDATES = 320     # cap on new stories sent to the model per run
BATCH = 20               # stories per model call
MAX_PAGE_FETCHES = 120   # article pages opened per run (preview images, videos, benchmarks)
PARALLEL = int(os.environ.get("AI_PARALLEL") or 4)  # model requests at the same time
TIME_BUDGET = 25 * 60    # seconds; after this no new batches start (the job limit is 45 min)
START = time.monotonic()
AI_MINUTES = int(os.environ.get("AI_MINUTES") or 22)  # model calls stop after this, so a run ends inside its time limit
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

AI_WORDS = re.compile(
    r"\b(AI|A\.I(?=\.)|AGI|LLMs?|GPT[\w.-]*|ChatGPT|Claude|Gemini|Llama|DeepSeek|Qwen|Mistral|Grok|"
    r"OpenAI|Anthropic|DeepMind|Hugging ?Face|agents?|agentic|robots?|robotics|humanoids?|neural|"
    r"transformers?|diffusion|machine learning|ML|inference|fine-?tun\w*|prompt\w*|embeddings?|"
    r"Copilot|Cursor|vibe.?cod\w*|Codex|Antigravity|Gemma|Alpha(?:Fold|Proof|Evolve|Geometry|Genome)\w*|"
    r"(?:Opus|Sonnet|Haiku|Fable) ?\d[\w.]*|(?:Opus|Sonnet|Haiku)(?: and|,| or| vs\.?) (?:Opus|Sonnet|Haiku)|Nemotron|Doubao|PixVerse|Seedream|open[- ]weights?|open[- ]models?|"
    r"open[- ]source models?|frontier models?|MCP|Ollama|Stable Diffusion|Sora|Veo|Midjourney|chatbots?|"
    r"Kling|Hailuo|MiniMax|Seedance|Seedream|Higgsfield|Black Forest Labs|Ideogram|Recraft|Suno|Udio|ElevenLabs|"
    r"Imagen|Lyria|Nano Banana|Kimi|Moonshot AI|GLM-?\d[\w.]*|Zhipu|Hunyuan|"
    # names that are also ordinary words only count in their AI form
    r"Runway (?:Gen|AI|ML|Aleph|Act)[\w.-]*|Flux[ .-]?(?:\d|Kontext|Pro|Dev|AI)[\w.]*|Luma (?:AI|Labs|Ray)\w*|"
    r"Pika ?(?:\d|Labs)[\w.]*|Wan ?\d[\w.]*|Genie ?\d|Firefly (?:Image|Video|\d)\w*|"
    r"text-to-(?:video|image|speech|music)|image model|video model|voice model|music model|world model)\b|"
    # Chinese: large model, artificial intelligence, agent, robot, embodied AI, generative, multimodal, text-to-image...
    r"模型|人工智能|智能体|机器人|具身智能|生成式|多模态|视频生成|图像生成|文生图|文生视频|图生视频|语音合成|AIGC|算力",
    re.I,
)
CJK_EDGE = re.compile(r"(?<=[\u3000-\u9fff\uff00-\uffef])(?=[A-Za-z0-9])|(?<=[A-Za-z0-9])(?=[\u3000-\u9fff\uff00-\uffef])")


def _model_names():
    """The names of the models the site follows (config/frontier.json and what the job found), so a headline that
    names one ('Muse Glimmer 1.5', 'Opus5.5 safeguards…') counts as AI news without saying 'AI'."""
    names = set()
    try:
        cfg = json.loads((ROOT / "config" / "frontier.json").read_text(encoding="utf-8"))
        for w in cfg.get("watch") or []:
            names |= {w.get("n") or ""} | set(w.get("also") or [])
    except Exception:
        pass
    try:
        for m in (json.loads(STATE.read_text(encoding="utf-8")).get("models") or {}).values():
            names.add(m.get("n") or "")
    except Exception:
        pass
    pats = sorted({re.sub(r"\\ ", r"[\\s-]?", re.escape(n.strip())) for n in names
                   if len(n.strip()) >= 5 and re.search(r"\d|\s", n.strip())}, key=len, reverse=True)
    return re.compile(r"(?<!\w)(?:" + "|".join(pats) + r")(?!\w)", re.I) if pats else None


class _AIText:
    """AI_RE.search(text): is the text about AI? In Chinese text, English names touch the characters around them
    ('谷歌Nano Banana 3'), so a space is put between the two scripts first."""
    names = None

    def search(self, text):
        text = CJK_EDGE.sub(" ", text or "")
        if self.names is None:
            self.names = _model_names() or False
        return AI_WORDS.search(text) or (self.names and self.names.search(text))


# links that are AI whatever the headline says: AI labs' sites and code, and .ai domains
AI_LINK_RE = re.compile(r"^https?://(?:[\w-]+\.)*(?:[\w-]+\.ai|openai\.com|anthropic\.com|deepmind\.(?:google|com)|"
                        r"huggingface\.co|mistral\.ai|x\.ai|ollama\.com|"
                        r"github\.com/(?:openai|anthropics|google-deepmind|deepseek-ai|qwenlm|meta-llama|"
                        r"huggingface|mistralai|moonshotai|zai-org))(?:[/?#]|$)", re.I)


def about_ai(text, url=""):
    """Is a story about AI: its words, or a link to an AI lab or product?"""
    return bool(AI_RE.search(text) or (url and AI_LINK_RE.match(url)))


AI_RE = _AIText()
YT_RE = re.compile(r"(?:youtube(?:-nocookie)?\.com/(?:embed/|watch\?v=|shorts/|live/)|youtu\.be/)([\w-]{11})")
NO_PAGE = ("news.ycombinator.com", "bsky.app", "youtube.com", "news.google.com", "x.com/", "twitter.com/")  # pages not worth opening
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
        q = p.query if host in ("youtube.com", "news.ycombinator.com", "lmarena.ai") else ""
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


RELAY = {"n": 0, "off": False}


def relayed(url, name):
    """A feed whose site turns away GitHub's servers (Substack does, by address), read through rss2json instead.
    The Reddit feeds need that service more, so this asks at most 12 times a run and stops at the first refusal."""
    if RELAY["off"] or RELAY["n"] >= 12:
        return None
    RELAY["n"] += 1
    try:
        r = HTTP.get("https://api.rss2json.com/v1/api.json", params={"rss_url": url}, timeout=25)
        j = r.json()
    except (requests.RequestException, ValueError):
        return None
    if not isinstance(j, dict) or j.get("status") != "ok":
        RELAY["off"] = r.status_code == 429
        return None
    out = feedparser.FeedParserDict(feed=feedparser.FeedParserDict(title=(j.get("feed") or {}).get("title") or ""), entries=[])
    for i in j.get("items") or []:
        at = parse_time(i.get("pubDate"))
        if at and i.get("link"):
            out.entries.append(feedparser.FeedParserDict(
                title=html.unescape(str(i.get("title") or "")), link=i["link"], published_parsed=at.timetuple(),
                summary=i.get("description") or "", content=[{"value": i.get("content") or ""}] if i.get("content") else []))
    if out.entries:
        status.pop(name, None)
        return out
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
    parsed = feedparser.parse(r.content) if r is not None else relayed(cfg["url"], name) if "403" in status.get(name, "") else None
    if parsed is None:
        return []
    if not parsed.entries:
        status[name] = "failed: no entries"
        return []
    out = []
    if cfg.get("x_links"):
        out += x_posts_from(parsed.entries, cfg, since)
    for e in parsed.entries[: cfg.get("max", 15)]:
        t = e.get("published_parsed") or e.get("updated_parsed")
        link = e.get("link")
        if not t or not link or not e.get("title"):
            continue
        if cfg.get("ai_only") and not about_ai(e.title + " " + (e.get("summary") or "")[:500], link):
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
                        author=cfg.get("author"), yt=yt, img=None if yt else feed_image(e, body, link),
                        talk=bool(cfg.get("talk"))))
    ok(name, len(out))
    return out


def x_posts_from(entries, cfg, since):
    """Newsletters like AI News round up the big posts on X and link them. Each linked post becomes a story
    (with the newsletter's text about it), so X is covered without X's paid API."""
    out, seen_tw = [], set()
    for e in entries[:5]:
        t = e.get("published_parsed") or e.get("updated_parsed")
        d = datetime(*t[:6], tzinfo=UTC) if t else NOW
        if d < since:
            continue
        body = (e.get("content") or [{}])[0].get("value") or e.get("summary") or ""
        soup = BeautifulSoup(body, "html.parser")
        for a in soup.find_all("a", href=True):
            m = TWEET_RE.search(a["href"])
            if not m:
                continue
            url = f"https://x.com/{m.group(1)}/status/{m.group(2)}"
            box = a.find_parent(["li", "p", "blockquote"]) or a
            text = re.sub(r"\s+", " ", box.get_text(" ", strip=True))[:600]
            if url in seen_tw or len(text) < 40:
                continue
            seen_tw.add(url)
            out.append(cand(url, f"@{m.group(1)}: {text[:110]}", f"Post on X by @{m.group(1)}, as summarised by "
                            f"{cfg['name']}: {text}", f"X via {cfg['name']}", "people", d,
                            author=f"@{m.group(1)}", quote=text, tw=url, link=box_link(box)))
            if len(out) >= cfg.get("x_max", 25):
                return out
    return out


def box_link(box):
    """The first outside link next to a post in a newsletter (the blog, model card or paper it points to)."""
    for a in box.find_all("a", href=True) if hasattr(box, "find_all") else []:
        h = a["href"]
        if h.startswith("https://") and not TWEET_RE.search(h) and not any(
                d in h for d in ("x.com/", "twitter.com/", "t.co/", "bsky.app", "substack.com/subscribe", "news.smol.ai")):
            return h
    return None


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
    items = from_feed({"name": name, "url": f"https://www.youtube.com/feeds/videos.xml?channel_id={cid}",
                       "hint": cfg.get("hint", ""), "talk": cfg.get("talk")}, since)
    if status.get(name, "").startswith("failed"):  # YouTube often refuses its feeds to GitHub's servers, not its pages
        items = youtube_page(cfg, name, since, cid)
    return [c for c in items if "/shorts/" not in c["url"] and "#short" not in c["title"].lower()]  # no Shorts


def youtube_page(cfg, name, since, cid=""):
    """A channel's newest videos, read from its page. The page gives ages ('1d ago'), not dates."""
    r = get(f"https://www.youtube.com/{'channel/' + cid if cid else '@' + cfg['handle']}/videos", name, cookies={"CONSENT": "YES+1"}, headers={"Accept-Language": "en"})
    m = YT_DATA_RE.search(r.text) if r is not None else None
    try:
        data = json.loads(m.group(1)) if m else None
    except ValueError:
        data = None
    if data is None:
        if r is not None:
            status[name] = "failed: channel page changed"
        return []
    found = []

    def walk(o):
        if isinstance(o, dict):
            v = o.get("lockupViewModel")
            if isinstance(v, dict) and re.fullmatch(r"[\w-]{11}", str(v.get("contentId") or "")):
                meta = json.dumps(v.get("metadata") or {})
                title = (((v.get("metadata") or {}).get("lockupMetadataViewModel") or {}).get("title") or {}).get("content")
                ago = re.search(r'"(\d+) (minute|hour|day|week)s? ago"', meta)
                if title and ago:
                    found.append((v["contentId"], title, int(ago.group(1)), ago.group(2)))
            for x in o.values():
                walk(x)
        elif isinstance(o, list):
            for x in o:
                walk(x)
    walk(data)
    out = []
    for vid, title, n, unit in found[:15]:
        at = NOW - n * {"minute": timedelta(minutes=1), "hour": timedelta(hours=1), "day": timedelta(days=1), "week": timedelta(days=7)}[unit]
        if at >= since:
            out.append(cand(f"https://www.youtube.com/watch?v={vid}", title, "", name, cfg.get("hint", ""), at, yt=vid, img=None,
                            talk=bool(cfg.get("talk"))))
    if "lockupViewModel" in m.group(1):  # none new is fine; no list at all means the page changed
        ok(name, len(out))
    else:
        status[name] = "failed: no videos on the channel page"
    return out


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
                        yt=m.group(1) if m else None, img=img, link=ext.get("uri")))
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
        hn = f"https://news.ycombinator.com/item?id={h['objectID']}"
        url = h.get("url") or hn
        if not about_ai(title + " " + text_of(h.get("story_text"), 400), url):
            continue
        hint = "uses" if title.lower().startswith("show hn") else ""
        m = YT_RE.search(url)
        text = f"{h.get('points', 0)} points, {h.get('num_comments', 0)} comments on Hacker News. " + text_of(h.get("story_text"), 400)
        out.append(cand(url, title, text, "Hacker News", hint, parse_time(h.get("created_at")) or NOW, hn=hn,
                        yt=m.group(1) if m else None))
    ok(name, len(out))
    return out


def show_hn(cfg, since):
    """Projects people show off on Hacker News; a lower points bar than the main front page."""
    name = "Hacker News · Show HN"
    r = get("https://hn.algolia.com/api/v1/search_by_date", name, params={
        "tags": "show_hn", "hitsPerPage": 200,
        "numericFilters": f"created_at_i>{int(since.timestamp())},points>{cfg.get('show_hn_min_points', 25)}"})
    if r is None:
        return []
    out = []
    for h in r.json().get("hits", []):
        title = h.get("title") or ""
        if not about_ai(title + " " + (h.get("story_text") or "")[:400], h.get("url") or ""):
            continue
        hn = f"https://news.ycombinator.com/item?id={h['objectID']}"
        text = (f"{h.get('points', 0)} points, {h.get('num_comments', 0)} comments on Hacker News (Show HN). "
                + text_of(h.get("story_text"), 600))
        out.append(cand(h.get("url") or hn, title, text, "Show HN", "uses",
                        parse_time(h.get("created_at")) or NOW, hn=hn))
    ok(name, len(out))
    return out


def github_new_repos(cfg, since):
    """New GitHub projects about AI that quickly gathered stars."""
    name = "GitHub · new AI projects"
    created = (NOW - timedelta(days=cfg.get("days", 10))).strftime("%Y-%m-%d")
    headers = {"Accept": "application/vnd.github+json"}
    if os.environ.get("GITHUB_TOKEN"):
        headers["Authorization"] = f"Bearer {os.environ['GITHUB_TOKEN']}"
    repos = {}
    for topic in cfg.get("topics", ["llm"]):
        r = get("https://api.github.com/search/repositories", name, headers=headers, params={
            "q": f"topic:{topic} created:>{created} stars:>{cfg.get('min_stars', 150)}",
            "sort": "stars", "order": "desc", "per_page": 15})
        if r is None:
            return []
        for repo in r.json().get("items", []):
            repos[repo["full_name"]] = repo
    out = []
    for repo in sorted(repos.values(), key=lambda x: -x.get("stargazers_count", 0))[: cfg.get("max", 15)]:
        d = parse_time(repo.get("created_at")) or NOW
        text = (f"New GitHub project with {repo.get('stargazers_count', 0)} stars since {d:%b %d}. "
                f"{repo.get('description') or ''} Topics: {', '.join(repo.get('topics', [])[:8])}.")
        out.append(cand(repo["html_url"], f"{repo['full_name']}: {repo.get('description') or ''}"[:200], text,
                        "GitHub", "uses", max(d, since)))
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
    out, copies = [], []
    for m in r.json():
        mid = m.get("id") or m.get("modelId")
        d = parse_time(m.get("createdAt"))
        if not mid or not d or d < NOW - timedelta(days=10) or QUANT_RE.search(mid):
            continue  # quantized and uncensored copies of a model are not new models
        if hf_derivative(mid, m.get("tags"), m.get("likes", 0)):
            copies.append(mid)
            continue
        out.append(cand(f"https://huggingface.co/{mid}", f"{mid} is trending on Hugging Face",
                        f"New model on Hugging Face. Task: {m.get('pipeline_tag') or 'unknown'}. "
                        f"Likes: {m.get('likes', 0)}. Downloads: {m.get('downloads', 0)}.",
                        "Hugging Face", "models", d))
        if len(out) >= cfg.get("trending_models", 12):
            break
    if copies:
        log(f"Skipped {len(copies)} trending fine-tunes of other labs' models: {', '.join(copies[:6])}")
    ok(name, len(out))
    return out


# labs whose fine-tune of another lab's model is still their own release (NVIDIA's Nemotron on Qwen, for example)
BIG_ORGS = {"nvidia", "microsoft", "google", "facebook", "meta-llama", "apple", "ibm-granite", "allenai", "amazon",
            "salesforce", "deepseek-ai", "qwen", "mistralai", "openai", "nousresearch", "moonshotai", "zai-org",
            "minimaxai", "tencent", "baidu", "bytedance-seed", "stepfun-ai", "black-forest-labs", "stabilityai"}


def hf_derivative(mid, tags, likes=0):
    """The other lab's model that this Hugging Face model is a copy of, or None. 'ukisai/Swift-Qwen4-35B-A3B' (a
    fine-tune that keeps Qwen's name) is a copy; 'ACE-Music/ACE-Music-V1-Flash' (a music model built on a Qwen base)
    is a new model. A very popular copy is kept."""
    org, own = mid.split("/")[0].lower(), plain(mid.split("/")[-1]).replace(" ", "")
    if org in BIG_ORGS or (likes or 0) >= 1500:
        return None
    for t in tags or []:
        m = re.fullmatch(r"base_model:(?:(?:finetune|adapter|merge|quantized):)?([\w.-]+)/([\w.-]+)", str(t))
        if not m or m.group(1).lower() == org:
            continue
        family = re.match(r"[a-z]+", plain(m.group(2)).replace(" ", ""))
        if family and len(family.group(0)) >= 3 and family.group(0) in own:
            return f"{m.group(1)}/{m.group(2)}"
    return None


def hf_model_base(mid):
    """Look a model up on Hugging Face: the other lab's model it was made from, if any ('' when it is original)."""
    try:
        r = HTTP.get(f"https://huggingface.co/api/models/{mid}", timeout=20)
        if r.status_code != 200:
            return None
        j = r.json()
    except Exception:
        return None
    tags = list(j.get("tags") or [])
    base = (j.get("cardData") or {}).get("base_model")
    for b in ([base] if isinstance(base, str) else base or []):
        tags.append(f"base_model:{b}")
    return hf_derivative(mid, tags, j.get("likes", 0)) or ""


def google_news(cfg, since):
    out, failed = [], 0
    for q in cfg.get("queries", []):
        name = f"Google News · {q[:40]}"
        r = get("https://news.google.com/rss/search", name,
                params={"q": f"{q} when:{WINDOW_DAYS}d", "hl": "en-US", "gl": "US", "ceid": "US:en"})
        if r is None:
            failed += 1
            continue
        status.pop(name, None)
        for e in feedparser.parse(r.content).entries[: cfg.get("per_query", 8)]:
            t = e.get("published_parsed")
            d = datetime(*t[:6], tzinfo=UTC) if t else NOW
            publisher = (e.get("source") or {}).get("title") or "Google News"
            title = re.sub(r"\s+-\s+[^-]+$", "", e.get("title", ""))
            if d < since or not title or not AI_RE.search(title):
                continue
            out.append(cand(e.link, title, f"Reported by {publisher}. " + text_of(e.get("summary"), 300),
                            f"{publisher} (via Google News)", cfg.get("hint", "models"), d))
    status["Google News search"] = f"ok: {len(out)} new" + (f", {failed} searches failed" if failed else "") \
        if failed < len(cfg.get("queries", [])) else "failed: every search failed"
    return out


GN_CTX = [["X", "X", ["X", "X"], None, None, 1, 1, "US:en", None, 1, None, None, None, None, None, 0, 1],
          "X", "X", 1, [1, 1, 1], 1, 1, None, 0, 0, None, 0]


def decode_google_news(url):
    """Google News RSS links hide the article; ask Google News for the real address (None if it won't say)."""
    m = re.search(r"news\.google\.com/(?:rss/)?(?:articles|read)/([^/?#]+)", url)
    if not m:
        return url
    aid = m.group(1)
    try:
        r = HTTP.get(f"https://news.google.com/rss/articles/{aid}", timeout=15,
                     params={"hl": "en-US", "gl": "US", "ceid": "US:en"})
        sg, ts = re.search(r'data-n-a-sg="([^"]+)"', r.text), re.search(r'data-n-a-ts="([^"]+)"', r.text)
        if not (sg and ts):
            return None
        inner = ["garturlreq", GN_CTX, aid, int(ts.group(1)) if ts.group(1).isdigit() else ts.group(1), sg.group(1)]
        body = "f.req=" + quote(json.dumps([[["Fbv4je", json.dumps(inner, separators=(",", ":")), None, "generic"]]],
                                           separators=(",", ":")))
        r = HTTP.post("https://news.google.com/_/DotsSplashUi/data/batchexecute", data=body, timeout=15,
                      headers={"Content-Type": "application/x-www-form-urlencoded;charset=UTF-8"})
        text = r.text.split("\n\n", 1)[-1].lstrip()
        if text.startswith(")]}'"):
            text = text.split("\n", 1)[-1]
        for row in json.loads(text):
            if isinstance(row, list) and len(row) >= 3 and isinstance(row[2], str) and "garturlres" in row[2]:
                payload = json.loads(row[2])
                if payload[0] == "garturlres" and str(payload[1]).startswith("http"):
                    return payload[1]
    except (requests.RequestException, ValueError, IndexError, TypeError):
        pass
    return None


def open_page(item):
    """page_info for a story, first swapping a Google News link for the real article (also on the card)."""
    url = item["u"]
    if "news.google.com" in url:
        real = decode_google_news(url)
        if not real:
            return None
        item["u"] = url = real
    if any(h in url for h in NO_PAGE):
        return None
    return page_info(url, official(url, item))


YT_DATA_RE = re.compile(r"(?:var ytInitialData|window\[\"ytInitialData\"\])\s*=\s*(\{.+?\});\s*</script>", re.S)


def youtube_search(query, words, limit=20):
    """Recent YouTube videos whose title names the model (all kinds; demo_videos() picks the output-only ones)."""
    try:
        r = HTTP.get("https://www.youtube.com/results", timeout=20, cookies={"CONSENT": "YES+1"},
                     params={"search_query": query, "sp": "EgIIBA=="})  # uploaded this month
        m = YT_DATA_RE.search(r.text) if r.ok else None
        data = json.loads(m.group(1)) if m else {}
    except (requests.RequestException, ValueError):
        return None
    if not data:
        return None  # blocked or page changed: try again next run
    found = []

    def walk(o):
        if isinstance(o, dict):
            v = o.get("videoRenderer")
            if isinstance(v, dict) and v.get("videoId"):
                found.append(v)
            for x in o.values():
                walk(x)
        elif isinstance(o, list):
            for x in o:
                walk(x)
    walk(data)
    txt = lambda x: (x or {}).get("simpleText") or "".join(run.get("text", "") for run in (x or {}).get("runs", []))
    out = []
    for v in found:
        title = txt(v.get("title"))
        if not re.fullmatch(r"[\w-]{11}", v["videoId"]) or not has_words(title, words):
            continue
        if "#short" in title.lower() or "/shorts/" in json.dumps(v.get("navigationEndpoint") or {}):
            continue  # YouTube Shorts are not used
        length = txt(v.get("lengthText"))
        secs = sum(int(x) * 60 ** k for k, x in enumerate(reversed(length.split(":")))) if re.fullmatch(r"[\d:]+", length) else None
        out.append({"id": v["videoId"], "t": title[:120], "ch": txt(v.get("ownerText"))[:60],
                    "ago": txt(v.get("publishedTimeText"))[:30], "views": txt(v.get("shortViewCountText"))[:20],
                    "len": secs})
        if len(out) >= limit:
            break
    return out


# titles that announce talking: reviews, news, tutorials, reactions, clickbait
TALK_RE = re.compile(
    r"\b(reviews?|tutorials?|how to|explained|explains?|guide|course|news|reacts?|reaction|vs\.?|versus|compar\w*|"
    r"beats?|insane|crazy|wild|changes everything|game.?changer|is here|just dropped|dropped|you need|free|tips|"
    r"breakdown|first look|hands.on|tested|testing|i tried|honest|worth it|should you|everything you|"
    r"podcast|interview|live ?stream|webinar|walkthrough|step by step|prompting|unlimited|secret)\b|[!?]{2,}|\?",
    re.I)
DEMO_QUERIES = {
    "video": ["{n} AI short film", "{n} showcase", "made with {n}", "{n} official"],
    "image": ["{n} showcase", "{n} examples", "{n} AI art", "{n} official"],
    "audio": ["{n} AI song", "{n} song", "made with {n}", "{n} demo", "{n} official"],
    "text": ["{n} demo", "made with {n}", "{n} one shot", "{n} official"],
    "robotics": ["{n} robot demo", "{n} official"],
    "3d": ["{n} demo", "{n} showcase", "{n} official"],
}
DEMO_PROMPT = """You choose YouTube videos that show what a new AI model actually produces, for a viewer who wants to
judge its output with their own eyes. Keep only videos that ARE the output: AI-generated short films, music videos or
songs, showcase reels, sample compilations, official launch clips from the model's maker, or screen recordings of the model working with no presenter. Reject every video where a person talks or narrates: reviews, news, tutorials,
explainers, reactions, commentary comparisons, "is here", "changes everything" and other clickbait. Use the title,
channel and length (pure output is usually short; videos over 10 minutes are almost never pure output).
When unsure, reject. Never invent ids.
Bluesky posts (ids starting with "b") are posts with images or a video: keep those whose text shows the media is
something the person generated with this model (a prompt, "made with", a result), not a screenshot of news, a chart
or a meme about it.
Reply with only JSON: {"keep": ["id1", "id2"]}, best first, at most 6. Reply {"keep": []} if none qualify."""


_BSKY_LOCK = threading.Lock()
_BSKY = {}


def bsky_token():
    """Bluesky search needs a signed-in account: an app password in the BLUESKY_HANDLE /
    BLUESKY_APP_PASSWORD secrets (Bluesky settings > Privacy and security > App passwords)."""
    with _BSKY_LOCK:
        if "tok" not in _BSKY:
            handle, pw = os.environ.get("BLUESKY_HANDLE"), os.environ.get("BLUESKY_APP_PASSWORD")
            tok = None
            if handle and pw:
                try:
                    r = HTTP.post("https://bsky.social/xrpc/com.atproto.server.createSession", timeout=20,
                                  json={"identifier": handle, "password": pw})
                    tok = r.json().get("accessJwt") if r.ok else None
                    if not tok:
                        log(f"  Bluesky sign-in failed (HTTP {r.status_code})")
                except (requests.RequestException, ValueError):
                    pass
            _BSKY["tok"] = tok
        return _BSKY["tok"]


def bsky_output(name, words):
    """Bluesky posts that name the model and carry images or a video (people posting what they generated)."""
    try:
        tok = bsky_token()
        if not tok and MODE != "probe":
            return []  # Bluesky search needs a signed-in account; without one, skip it quietly
        host = "https://bsky.social" if tok else "https://public.api.bsky.app"
        r = HTTP.get(f"{host}/xrpc/app.bsky.feed.searchPosts", timeout=20,
                     headers={"Authorization": f"Bearer {tok}"} if tok else {}, params={
            "q": name, "sort": "top", "limit": 50, "since": (NOW - timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")})
        if not r.ok:
            status["Bluesky search (for model output)"] = (
                f"failed: HTTP {r.status_code}" + ("" if tok else "; Bluesky search needs sign-in: add the "
                                                   "BLUESKY_HANDLE and BLUESKY_APP_PASSWORD secrets"))
            return None
        status["Bluesky search (for model output)"] = "ok"
        posts = r.json().get("posts", [])
    except (requests.RequestException, ValueError, AttributeError, TypeError):
        return None
    out = []
    for post in posts:
        text = (post.get("record") or {}).get("text") or ""
        if not has_words(text, words):
            continue
        embed = post.get("embed") or {}
        media = embed.get("media") or embed  # recordWithMedia wraps the media
        pics = [clean_img(i.get("fullsize") or i.get("thumb")) for i in (media.get("images") or [])]
        pics = [x for x in pics if x][:4]
        vthumb = clean_img(media.get("thumbnail")) if "video" in str(media.get("$type", "")) else None
        if not pics and not vthumb:
            continue
        handle = (post.get("author") or {}).get("handle", "")
        rkey = post.get("uri", "").rsplit("/", 1)[-1]
        out.append({"bs": f"https://bsky.app/profile/{handle}/post/{rkey}", "t": text[:200], "ch": f"@{handle}",
                    "img": pics, "vthumb": vthumb, "likes": post.get("likeCount", 0)})
    out.sort(key=lambda x: -x["likes"])
    return out[:12]


CIVITAI = "https://civitai.com/api/v1"


def civitai_safe(x):
    """Only images Civitai rates safe for everyone (its gallery also holds adult content)."""
    lvl = x.get("nsfwLevel")
    return (lvl in (1, "None") or (lvl is None and x.get("nsfw") is False)) and not x.get("nsfw") is True


def civitai_output(item, limit=6):
    """Most-liked safe images and videos people made with the model on Civitai (mostly open image/video models).
    None if Civitai could not be reached; [] if it has no matching model."""
    words = search_words(item.get("mn") or "")
    if not words:
        return []
    try:
        r = HTTP.get(f"{CIVITAI}/models", timeout=25, params={"query": " ".join(words[:2]), "limit": 20, "nsfw": "false"})
        if not r.ok:
            status["Civitai (for model output)"] = f"failed: HTTP {r.status_code}"
            return None
        status["Civitai (for model output)"] = "ok"
        versions = []
        for m in r.json().get("items", []):
            for v in m.get("modelVersions") or []:
                label = f"{m.get('name', '')} {v.get('name', '')} {v.get('baseModel', '')}"
                if app_matches(label, words):
                    versions.append(v["id"])
        out, seen_u = [], set()
        for vid in versions[:3]:
            r = HTTP.get(f"{CIVITAI}/images", timeout=25, params={
                "modelVersionId": vid, "sort": "Most Reactions", "period": "Month", "nsfw": "None", "limit": 30})
            if not r.ok:
                continue
            for x in r.json().get("items", []):
                url = x.get("url") or ""
                if not url.startswith("https://") or url in seen_u or not civitai_safe(x):
                    continue
                seen_u.add(url)
                prompt = str((x.get("meta") or {}).get("prompt") or "")[:160]
                out.append({"cv": f"https://civitai.com/images/{x.get('id')}", "t": prompt, "ch": f"@{x.get('username') or 'someone'}",
                            "u": url, "video": x.get("type") == "video",
                            "likes": sum((x.get("stats") or {}).get(k, 0) for k in ("likeCount", "heartCount"))})
        out.sort(key=lambda x: -x["likes"])
        return [{k: x[k] for k in ("cv", "t", "ch", "u", "video")} for x in out[:limit]]
    except (requests.RequestException, ValueError, KeyError, TypeError, AttributeError):
        return None


def app_matches(space_id, words):
    """A demo app counts only if its name has every word of the model name, version included
    ('ideogram-4.6' matches Ideogram 4.6; 'seedance-2-5' does not match Seedance 2.6)."""
    flat = re.sub(r"[^a-z0-9]", "", plain(space_id.split("/")[-1]))
    joined = "".join(re.sub(r"[^a-z0-9]", "", w) for w in words)
    if len(joined) < 6:  # 'pi 1': the name must appear as one piece ('pi1', 'pi-1')
        return joined in flat
    return all(re.sub(r"[^a-z0-9]", "", w) in flat for w in words)


def hf_apps(item):
    """Hugging Face Spaces (demo apps) where the model can be tried."""
    words = search_words(item.get("mn") or "")
    if not words:
        return []
    m = re.match(r"https://huggingface\.co/(?!spaces/|papers/|blog/)([\w.-]+/[\w.-]+)", item.get("u", ""))
    try:
        if m:  # an open model: Spaces that use it
            r = HTTP.get(f"https://huggingface.co/api/models/{m.group(1)}", params={"expand[]": "spaces"}, timeout=20)
            ids = [sid for sid in (r.json().get("spaces") or []) if app_matches(sid, words)] if r.ok else []
        else:
            r = HTTP.get("https://huggingface.co/api/spaces", timeout=20,
                         params={"search": words[0], "sort": "likes", "direction": -1, "limit": 20})
            ids = [sp["id"] for sp in (r.json() if r.ok else []) if app_matches(sp["id"], words)]
    except (requests.RequestException, ValueError, KeyError, TypeError, AttributeError):
        return None
    ids = [sid for sid in ids if not UNSAFE_APP_RE.search(sid)]
    return [{"n": sid.split("/")[-1].replace("-", " ")[:60], "u": f"https://huggingface.co/spaces/{sid}"} for sid in ids[:3]]


UNSAFE_APP_RE = re.compile(r"uncensor|abliterat|heretic|nsfw|jailbreak|unfilter|nude|porn", re.I)


def demo_videos(item):
    """YouTube videos that show the model's real output (no talking heads). None if YouTube could not be searched."""
    name = item.get("mn") or ""
    words = search_words(name)
    if not words:
        return []
    found, ok_any, named = {}, False, 0
    for q in DEMO_QUERIES.get(item.get("mo"), ["{n} demo", "{n} official"]) + ["{n}"]:
        if q == "{n}" and found:
            continue  # plain search only when the targeted ones found nothing
        vids = youtube_search(q.format(n=name), words)
        if vids is None:
            continue
        ok_any = True
        named += len(vids)
        for v in vids:
            if v["id"] in found or TALK_RE.search(v["t"]) or (v["len"] and v["len"] > 15 * 60):
                continue
            found[v["id"]] = v
    posts = bsky_output(name, words)
    if not ok_any and posts is None:
        return None
    posts = posts or []
    log(f"  demos for {name}: {named} videos name it, {len(found)} are not talk by title, {len(posts)} Bluesky posts with media")
    if not found and not posts:
        return []
    rows = [{"id": v["id"], "title": v["t"], "channel": v["ch"],
             "length": f"{v['len'] // 60}:{v['len'] % 60:02d}" if v["len"] else "?"} for v in list(found.values())[:30]]
    by_post = {f"b{n}": p_ for n, p_ in enumerate(posts)}
    rows += [{"id": k, "title": p_["t"], "channel": p_["ch"] + " on Bluesky",
              "length": "video post" if p_["vthumb"] else f"{len(p_['img'])} image post"} for k, p_ in by_post.items()]
    try:
        keep = parse_json(chat(DEMO_PROMPT, json.dumps({"model": name, "kind": item.get("mo") or "", "videos": rows},
                                                       ensure_ascii=False), max_tokens=4000)).get("keep", [])
    except (RuntimeError, ValueError) as e:
        log(f"  demo video choice failed for {name}: {e}")
        return None
    picked = []
    for k in keep:
        if k in found:
            picked.append({f: found[k][f] for f in ("id", "t", "ch", "ago", "views")})
        elif k in by_post:
            picked.append({f: by_post[k][f] for f in ("bs", "t", "ch", "img", "vthumb")})
    picked = picked[:6]
    log(f"  demos for {name}: kept {len(picked)} of {[r_['title'][:40] for r_ in rows][:14]}")
    return picked


GREEK = {"α": "alpha", "β": "beta", "γ": "gamma", "δ": "delta", "ε": "epsilon", "θ": "theta", "λ": "lambda",
         "μ": "mu", "π": "pi", "σ": "sigma", "τ": "tau", "φ": "phi", "χ": "chi", "ψ": "psi", "ω": "omega"}


def plain(text):
    """Lower case, Greek letters spelled out ('π1' -> 'pi 1'), 'v6.1' -> '6.1', other symbols -> spaces."""
    t = (text or "").lower()
    for g, w in GREEK.items():
        t = t.replace(g, f" {w} ")
    return re.sub(r"\bv(?=\d)", "", re.sub(r"[^a-z0-9.]+", " ", t))


def has_words(text, words):
    """Every word of the model name is in the text (short words like 'pi' or '1' only as whole words)."""
    low = plain(text)

    def one(w):
        if len(w) > 3:
            return w in low
        before = r"(?<![0-9.])" if w[0].isdigit() else r"(?<![a-z0-9])"   # 'kling4.5' still counts for '4.5'
        after = r"(?![0-9]|\.\d)" if w[-1].isdigit() else r"(?![a-z])"
        return re.search(before + re.escape(w) + after, low) is not None
    return all(one(w) for w in words)


def search_words(name):
    """'Kling 4.5' -> ['kling', '4.5']: words a video title must contain to count as about this model."""
    name = re.split(r"[,;/]| and ", name)[0]  # "HiDream-O1-Video, HiDream-A1" -> the first model
    words = plain(name).split()
    return [w for w in words if w not in ("ai", "the", "model", "preview")][:3]


# ---------------------------------------------------------------- leaderboards

ARENA = "lmarena-ai/leaderboard-dataset"


def board_modality(variant):
    """The medium a leaderboard measures: text, code (coding and agents), vision (understanding pictures),
    image, video, audio or 3d. None for boards we don't show (the agent sub-scores)."""
    v = variant.lower().replace("_style_control", "")
    if v.startswith("agent_"):
        return None
    if v in ("agent", "webdev") or "code" in v:
        return "code"
    if v == "vision":
        return "vision"
    if v in ("search", "search_factuality", "document"):
        return "text"
    if "video" in v:
        return "video"
    if "image" in v:
        return "image"
    if any(w in v for w in ("speech", "tts", "audio", "voice", "music")):
        return "audio"
    if "3d" in v:
        return "3d"
    if v.startswith("text") or "webdev" in v or "code" in v:
        return "text"
    return None


def board_label(variant):
    v = variant.lower().replace("_style_control", "").replace("_", "-")
    return {"text": "Text", "webdev": "WebDev (coding)", "agent": "Agents", "vision": "Vision", "search": "Search",
            "document": "Documents", "text-factuality": "Factuality", "search-factuality": "Search factuality"
            }.get(v, v.replace("-", " ").capitalize())


def arena_boards(cfg):
    """Current top models on each LMArena leaderboard (people vote between two anonymous answers).
    Reads LMArena's official dataset on Hugging Face: one folder per leaderboard, a latest-*.parquet in each."""
    name = "Leaderboards · LMArena"
    import pyarrow.parquet as pq  # only needed here
    r = get(f"https://huggingface.co/api/datasets/{ARENA}/tree/main", name)
    if r is None:
        return {}
    folders = [e["path"] for e in r.json() if isinstance(e, dict) and e.get("type") == "directory"]
    skip = set(cfg.get("skip_boards", []))
    # "text" and "text_style_control" rank the same models; keep the style-controlled one (Arena's default view)
    for f in folders:
        if f.endswith("_style_control") and f[: -len("_style_control")] in folders:
            skip.add(f[: -len("_style_control")])
    boards = {}
    for folder in folders:
        mod = board_modality(folder)
        if not mod or folder in skip:
            continue
        t = get(f"https://huggingface.co/api/datasets/{ARENA}/tree/main/{folder}", name)
        files = sorted(e["path"] for e in (t.json() if t is not None else []) if isinstance(e, dict)
                       and str(e.get("path", "")).endswith(".parquet") and "/latest" in e["path"])
        if not files:
            continue
        rows = []
        for f in files[:4]:
            pr = get(f"https://huggingface.co/datasets/{ARENA}/resolve/main/{f}", name, timeout=60)
            if pr is not None:
                rows += pq.read_table(io.BytesIO(pr.content)).to_pylist()
        if not rows:
            continue
        if any("category" in x for x in rows):
            rows = [x for x in rows if str(x.get("category", "overall")) in ("overall", "")] or rows
        dates = [str(x.get("leaderboard_publish_date") or "")[:10] for x in rows]
        latest = max(dates)
        rows = [x for x, d in zip(rows, dates) if d == latest]
        ncol = next((c for c in ("model_name", "model", "name") if c in rows[0]), None)
        scol = next((c for c in ("rating", "score", "index_score") if c in rows[0]), None)
        if not ncol or not scol:
            continue
        rows.sort(key=lambda x: (x.get("rank") or 9999, -(x.get(scol) or 0)))
        top, names = [], set()
        for x in rows:
            n = str(x.get(ncol) or "").strip()
            if not n or n in names:
                continue
            names.add(n)
            sc = float(x.get(scol) or 0)  # an Elo-style rating, or a share of tasks done (the agent board: 0.35)
            top.append({"n": n, "org": str(x.get("organization") or "").strip(), "rank": int(x.get("rank") or len(top) + 1),
                        "score": round(sc) if sc > 10 else round(sc, 3)})
            if len(top) >= cfg.get("top", 10):
                break
        boards[f"lmarena:{folder}"] = {"mod": mod, "label": board_label(folder), "site": "LMArena", "date": latest,
                                      "url": f"https://lmarena.ai/leaderboard/{folder.replace('_style_control', '').replace('_', '-')}",
                                      "top": top}
    status[name] = f"ok: {len(boards)} leaderboards" if boards else "failed: no leaderboards read"
    return boards


def aa_boards(cfg):
    """Artificial Analysis arenas (image, video, speech). Optional: needs a free API key in ARTIFICIAL_ANALYSIS_API_KEY."""
    key = os.environ.get("ARTIFICIAL_ANALYSIS_API_KEY")
    if not key:
        return {}
    name = "Leaderboards · Artificial Analysis"
    boards = {}
    for path, mod, label in (("text-to-image", "image", "Text to image"), ("image-editing", "image", "Image editing"),
                             ("text-to-video", "video", "Text to video"), ("image-to-video", "video", "Image to video"),
                             ("text-to-speech", "audio", "Text to speech")):
        r = get(f"https://artificialanalysis.ai/api/v2/data/media/{path}", name, headers={"x-api-key": key})
        if r is None:
            continue
        rows = [x for x in (r.json().get("data") or []) if isinstance(x, dict) and x.get("elo")]
        rows.sort(key=lambda x: -float(x["elo"]))
        top = [{"n": str(x.get("name") or ""), "org": str((x.get("model_creator") or {}).get("name") or ""),
                "rank": n + 1, "score": round(float(x["elo"]))} for n, x in enumerate(rows[: cfg.get("top", 10)])]
        if top:
            boards[f"aa:{path}"] = {"mod": mod, "label": label, "site": "Artificial Analysis", "date": NOW.date().isoformat(),
                                    "url": f"https://artificialanalysis.ai/text-to-{path.split('-')[-1]}/arena" if path.startswith("text") else "https://artificialanalysis.ai/",
                                    "top": top}
    status[name] = f"ok: {len(boards)} leaderboards" if boards else "failed: no leaderboards read"
    return boards


def leaderboards(cfg, state):
    """Read the leaderboards and turn models that newly entered a top 10 into candidate stories,
    so frontier models from any company are caught, not only from labs we follow."""
    boards = {}
    for job in (lambda: arena_boards(cfg), lambda: aa_boards(cfg)):
        try:
            boards.update(job())
        except Exception as e:  # a changed dataset must not stop the run
            log(f"  leaderboard error: {type(e).__name__}: {e}")
    before = state.get("boards") or {}
    out = []
    for key, b in boards.items():
        old = {m["n"] for m in (before.get(key) or {}).get("top", [])}
        if not old:  # first time we see this board: remember it without announcing everything on it
            continue
        for m in b["top"]:
            if m["n"] in old:
                continue
            neighbours = ", ".join(f"#{x['rank']} {x['n']} ({x['org']})" for x in b["top"][:5])
            out.append(cand(f"{b['url']}?model={quote(m['n'])}",
                            f"{m['n']}{' by ' + m['org'] if m['org'] else ''} enters the {b['site']} {b['label']} top 10 at #{m['rank']}",
                            f"New entry on the {b['site']} {b['label']} leaderboard, where people vote between anonymous outputs. "
                            f"{m['n']} from {m['org'] or 'an unknown maker'} is ranked #{m['rank']} with a rating of {m['score']}. "
                            f"Current top 5: {neighbours}.", b["site"], "models", NOW, mn=m["n"], mo=b["mod"]))
    if boards:
        state["boards"] = {**before, **boards}
    return out


def frontier_of(state):
    """Leaders per modality, from the latest leaderboards: {modality: [{n, org, rank, board, site, url}]}."""
    out = {}
    for b in (state.get("boards") or {}).values():
        for m in b["top"][:5]:
            out.setdefault(b["mod"], []).append({**m, "board": b["label"], "site": b["site"], "url": b["url"]})
    return out


def board_list(state):
    """Every leaderboard's current top 10 for the site, with the day each model entered it ('since'; empty when it
    was already there the first time we looked), so the site can show newcomers and new leaders."""
    seen = state.setdefault("board_seen", {})
    out = []
    for key, b in sorted((state.get("boards") or {}).items()):
        first = key not in seen
        had = seen.setdefault(key, {})
        top = []
        for m in b.get("top") or []:
            if m["n"] not in had:
                had[m["n"]] = "" if first else NOW.date().isoformat()
            top.append({**m, "since": had[m["n"]]})
        names = {m["n"] for m in top}
        seen[key] = {n: d for n, d in had.items() if n in names}  # a model that drops out and returns counts as new
        out.append({"k": key, "mod": b["mod"], "label": b["label"], "site": b["site"], "url": b["url"],
                    "date": b.get("date", ""), "top": top})
    return out


def name_tokens(name):
    t = re.sub(r"[^a-z0-9.]+", " ", name.lower()).split()
    return [re.sub(r"^v(?=\d)", "", w).rstrip(".") for w in t if w not in ("ai", "model", "the", "by")]


def frontier_badge(item, frontier):
    """'#2 in Text to video (LMArena)' when the story's model is on a current top-5 leaderboard."""
    want = name_tokens(item.get("mn") or "")
    if not want:
        return None
    best = None
    for rows in frontier.values():
        for m in rows:
            have = set(name_tokens(m["n"]))
            if all(w in have for w in want) and (best is None or m["rank"] < best["rank"]):
                best = m
    return {"rank": best["rank"], "board": best["board"], "site": best["site"], "url": best["url"]} if best else None


def bluesky_search(cfg, since):
    """Most-liked recent Bluesky posts for AI searches: the closest free stand-in for 'AI on X'."""
    name = "Bluesky search"
    tok = bsky_token()
    if not tok:
        return []
    out, seen_p = [], set()
    for q in cfg.get("queries", []):
        try:
            r = HTTP.get("https://bsky.social/xrpc/app.bsky.feed.searchPosts", timeout=20,
                         headers={"Authorization": f"Bearer {tok}"},
                         params={"q": q, "sort": "top", "limit": 40, "since": since.strftime("%Y-%m-%dT%H:%M:%SZ")})
            posts = r.json().get("posts", []) if r.ok else []
            if not r.ok:
                status[name] = f"failed: HTTP {r.status_code}"
        except (requests.RequestException, ValueError):
            continue
        for post in posts:
            rec = post.get("record") or {}
            text = (rec.get("text") or "").strip()
            if post.get("uri") in seen_p or len(text) < 60 or post.get("likeCount", 0) < cfg.get("min_likes", 50):
                continue
            seen_p.add(post.get("uri"))
            author = post.get("author") or {}
            handle = author.get("handle", "")
            url = f"https://bsky.app/profile/{handle}/post/{post.get('uri', '').rsplit('/', 1)[-1]}"
            embed = post.get("embed") or {}
            media = embed.get("media") or embed
            ext = embed.get("external") or media.get("external") or {}
            pics = media.get("images") or []
            img = clean_img((pics[0].get("thumb") if pics else None) or media.get("thumbnail") or ext.get("thumb"))
            note = f" [Linked: {ext.get('title', '')} {ext.get('uri', '')}]" if ext else ""
            m = YT_RE.search(ext.get("uri", "") + " " + text)
            out.append(cand(url, text[:120], f"{post.get('likeCount', 0)} likes on Bluesky. " + text + note, "Bluesky",
                            "people", parse_time(rec.get("createdAt")) or NOW, author=author.get("displayName") or handle,
                            quote=text[:600], yt=m.group(1) if m else None, img=img, link=ext.get("uri")))
    out.sort(key=lambda c: -int(re.match(r"\d+", c["text"]).group(0)))
    out = out[: cfg.get("max", 30)]
    status.setdefault(name, f"ok: {len(out)} new")
    return out


def hf_spaces(cfg, since):
    name = "Hugging Face trending Spaces"
    r = get("https://huggingface.co/api/spaces", name,
            params={"sort": "trendingScore", "direction": -1, "limit": 50})
    if r is None:
        return []
    out = []
    for sp in r.json():
        sid = sp.get("id")
        d = parse_time(sp.get("createdAt"))
        if not sid or not d or d < NOW - timedelta(days=cfg.get("spaces_days", 14)):
            continue
        out.append(cand(f"https://huggingface.co/spaces/{sid}", f"{sid} is a trending Hugging Face Space",
                        f"Trending app on Hugging Face Spaces. Likes: {sp.get('likes', 0)}. "
                        f"Tags: {', '.join((sp.get('tags') or [])[:8])}.", "Hugging Face Spaces", "uses", max(d, since)))
        if len(out) >= cfg.get("trending_spaces", 8):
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
        jobs.append(lambda: show_hn(cfg["hacker_news"], since))
    if "bluesky_search" in cfg:
        jobs.append(lambda: bluesky_search(cfg["bluesky_search"], since))
    if "google_news" in cfg:
        jobs.append(lambda: google_news(cfg["google_news"], since))
    if "github_new_repos" in cfg:
        jobs.append(lambda: github_new_repos(cfg["github_new_repos"], since))
    if "hugging_face" in cfg:
        jobs.append(lambda: hf_papers(cfg["hugging_face"], since))
        jobs.append(lambda: hf_trending(cfg["hugging_face"]))
        jobs.append(lambda: hf_spaces(cfg["hugging_face"], since))
    if "leaderboards" in cfg:
        jobs.append(lambda: leaderboards(cfg["leaderboards"], state))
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

def post_with_deadline(url, seconds=170, **kw):
    """A POST that ends after this many seconds in all. A model that keeps the line open without answering once held a
    run until GitHub stopped it, and the run's news was lost (requests' own timeout only counts silence)."""
    end = time.monotonic() + seconds
    r = HTTP.post(url, stream=True, timeout=(20, 90), **kw)
    parts = []
    try:
        for part in r.iter_content(65536):
            parts.append(part)
            if time.monotonic() > end:
                raise requests.Timeout(f"no full answer in {seconds} seconds")
    finally:
        r.close()
    r._content, r._content_consumed = b"".join(parts), True
    return r


REASON = {}  # model -> how it thinks, from OpenRouter's own list


def set_thinking(body, think, max_tokens, more=False):
    """A model that reasons can spend its whole answer on it. Each takes a different setting: off, only less, or none."""
    body.pop("reasoning", None)
    body["max_tokens"] = max_tokens * (2 if more else 1)
    if not (think or more):
        return
    r = REASON.get(body["model"]) or {}
    if r.get("mandatory"):  # it always thinks: as little as it allows, with room left for the answer
        if "low" in (r.get("supported_efforts") or []):
            body["reasoning"] = {"effort": "low"}
        body["max_tokens"] = max_tokens * (4 if more else 3)
    else:
        body["reasoning"] = {"enabled": False} if think == "off" else {"effort": "low"}


def chat(system, user, max_tokens=6000, images=None, think=None):
    """images: data URLs of pictures for the model to look at (benchmark charts)."""
    if os.environ.get("AI_FAKE"):  # offline testing
        return fake_chat(("[with %d images] " % len(images) if images else "") + user)
    content = [{"type": "text", "text": user}] + [{"type": "image_url", "image_url": {"url": u}} for u in images] \
        if images else user
    with CALL_LOCK:  # keep to the free tier's limits: a budget per run and a gap between calls
        if CALLS["out"]:
            raise RuntimeError(f"Model API error: {CALLS['out']}")
        if CALLS["max"] and CALLS["n"] >= CALLS["max"]:
            CALLS["out"] = f"this run's budget of {CALLS['max']} calls is used up; the rest waits for the next run"
            log(f"  {CALLS['out']}")
            raise RuntimeError(f"Model API error: {CALLS['out']}")
        if time.monotonic() - START > AI_MINUTES * 60:  # the run must finish: what's left waits for the next run
            CALLS["out"] = f"{AI_MINUTES} minutes of model calls is this run's share; the rest waits for the next run"
            log(f"  {CALLS['out']}")
            raise RuntimeError(f"Model API error: {CALLS['out']}")
        CALLS["n"] += 1
        wait = CALLS["last"] + CALLS["gap"] - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        CALLS["last"] = time.monotonic()
    body = {"model": os.environ.get("AI_VISION_MODEL") or MODEL if images else MODEL, "max_tokens": max_tokens,
            "temperature": 0.1 if images else 0.2,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": content}]}
    kind = "vision" if images else "text"
    order = [m for m in FALLBACK[kind] if m not in DOWN] or [body["model"]]

    def next_model(why, down=False):  # busy: try the next one, it may come back; down: drop it for this run
        with CALL_LOCK:
            if len(order) > 1:
                log(f"  {order[0]} {why}; switching to {order[1]}")
                bad = order.pop(0)
                if down:
                    DOWN.add(bad)
                else:
                    order.append(bad)
                FALLBACK[kind] = order[:]
                body["model"] = order[0]
                set_thinking(body, think, max_tokens)
                return True
        return False

    if order:
        body["model"] = order[0]
    set_thinking(body, think, max_tokens)
    busy, longer = 0, set()
    for attempt in range(max(8, 2 * len(order))):  # twice round all of them: free models are often all busy for a minute
        if attempt and time.monotonic() - START > (AI_MINUTES + 1) * 60:
            break
        try:
            r = post_with_deadline(f"{API_BASE}/chat/completions", json=body, seconds=110 if think else 170,
                                   headers={"Authorization": f"Bearer {API_KEY}"})
        except requests.RequestException as e:
            if time.monotonic() - START > (AI_MINUTES + 1) * 60:
                break
            log(f"  model request error: {e}; retrying")
            if not next_model("does not answer"):
                time.sleep(10 * (attempt + 1))
            continue
        if r.status_code == 429 and r.headers.get("X-RateLimit-Remaining") == "0":
            try:
                reset = float(r.headers.get("X-RateLimit-Reset") or 0)
            except ValueError:
                reset = 0
            reset = reset / 1000 if reset > 1e12 else reset
            if reset - time.time() > 180:  # the day's free requests are used up: stop asking until tomorrow
                CALLS["out"] = "the model's daily free requests are used up; the rest waits for the next run"
                log(f"  {CALLS['out']}")
                raise RuntimeError(f"Model API error: {CALLS['out']}")
        if r.status_code == 400 and "reasoning" in body:  # a provider that takes no reasoning setting: ask plainly
            body.pop("reasoning")
            continue
        if r.status_code in (400, 404) and ("Provider returned error" in r.text or "No endpoints" in r.text) and next_model("is down at its provider", True):
            continue
        if r.status_code in (429, 500, 502, 503, 504):
            busy += 1
            if r.status_code == 429 and not CALLS.get("said429"):
                CALLS["said429"] = 1
                log(f"  OpenRouter says: {re.sub(r'\\s+', ' ', r.text)[:300]} "
                    f"(requests left today: {r.headers.get('X-RateLimit-Remaining', '?')})")
            if next_model(f"is busy (HTTP {r.status_code})"):
                if busy % len(order) == 0:  # every one of them was busy
                    if time.monotonic() - START + 30 > AI_MINUTES * 60:
                        break
                    time.sleep(30)
                continue
            wait = min(90, float(r.headers.get("Retry-After") or 0) or 10 * 2 ** attempt)
            if time.monotonic() - START + wait > AI_MINUTES * 60:
                break  # no time left this run to wait for it
            log(f"  model busy (HTTP {r.status_code}); waiting {wait}s")
            time.sleep(wait)
            continue
        if r.status_code >= 400:
            raise RuntimeError(f"Model API error {r.status_code}: {r.text[:400]}")
        try:
            j = r.json()
            choice = (j.get("choices") or [{}])[0]
        except (ValueError, AttributeError):
            j, choice = {}, {}
        text = str((choice.get("message") or {}).get("content") or "").strip()
        if not text:  # an empty answer: out of tokens while thinking, or an error inside a 200 reply
            why = choice.get("finish_reason") or str((j.get("error") or {}).get("message") or "no content")[:80]
            log(f"  {body['model']} answered nothing ({why})")
            if why == "length" and body["model"] not in longer:  # it thought until it ran out: once more, thinking less
                longer.add(body["model"])
                set_thinking(body, think, max_tokens, more=True)
                continue
            if not next_model("answers nothing") and attempt >= 2:
                break
            continue
        return text
    raise RuntimeError("Model API kept failing")


def parse_json(text):
    text = re.sub(r"<think>.*?(?:</think>|$)", "", text, flags=re.S)  # also a thought that was never closed
    a, b = text.find("{"), text.rfind("}")
    if a < 0 or b < a:
        raise ValueError(f"no JSON object in reply: {re.sub(r'\s+', ' ', text)[:120]!r}")
    return json.loads(text[a: b + 1])


FREE_PREFERENCE = ("deepseek", "qwen", "kimi", "moonshot", "glm", "z-ai", "nemotron-3-ultra", "gemini", "gemma",
                   "llama", "meta", "mistral", "intellect", "nvidia", "openai")
SMALL_MODEL_RE = re.compile(r"\b\d(?:\.\d)?b\b|nano|mini|tiny|lite|lightning|fast|toolcall|guard|-\d{1,2}b-a\d", re.I)
FALLBACK = {"text": [], "vision": []}  # free models to try in turn when one is busy or down
DOWN = set()  # models that failed this run


def free_models(rows, vision=False):
    """OpenRouter's free models that write text, best first: a known lab first, then the longest context.
    Aliases ('~...-latest'), routers, music models and small models are left out."""
    def free(m):
        p = m.get("pricing") or {}
        return str(m.get("id", "")).endswith(":free") or (str(p.get("prompt")) in ("0", "0.0") and str(p.get("completion")) in ("0", "0.0"))

    def fits(m):
        a = m.get("architecture") or {}
        mid = str(m.get("id") or "")
        return (free(m) and mid and not mid.startswith("~") and "router" not in mid and mid != "openrouter/free"
                and (a.get("output_modalities") or ["text"]) == ["text"] and not SMALL_MODEL_RE.search(mid)
                and (not vision or "image" in (a.get("input_modalities") or [])))

    def score(m):
        mid = m["id"].lower()
        pref = next((n for n, w in enumerate(FREE_PREFERENCE) if w in mid), len(FREE_PREFERENCE))
        return (pref, -(m.get("context_length") or 0))
    return [m["id"] for m in sorted((m for m in rows if fits(m)), key=score)]


def pick_free_model(rows, vision=False):
    got = free_models(rows, vision)
    return got[0] if got else ""


def check_model():
    global MODEL
    if os.environ.get("AI_FAKE"):
        return
    if not API_KEY:
        sys.exit("Missing API key: add the OPENROUTER_API_KEY (or OPENCODE_API_KEY) secret in the repository settings.")
    try:
        r = HTTP.get(f"{API_BASE}/models", headers={"Authorization": f"Bearer {API_KEY}"}, timeout=30)
        rows = r.json().get("data", []) if r.ok else []
        ids = [m.get("id") for m in rows]
    except (requests.RequestException, ValueError):
        rows, ids = [], []
    if not MODEL:
        text = free_models(rows)
        REASON.update({m["id"]: m["reasoning"] for m in rows if isinstance(m.get("reasoning"), dict) and m.get("id")})
        if not text:
            sys.exit("Could not find a free model on OpenRouter. Set the AI_MODEL repository variable to one.")
        MODEL = text[0]
        FALLBACK["text"] = text[:7]
        if not os.environ.get("AI_VISION_MODEL"):
            vis = free_models(rows, vision=True)
            if vis:
                os.environ["AI_VISION_MODEL"] = vis[0]
                FALLBACK["vision"] = vis[:4]
        log(f"Picked OpenRouter's free models {', '.join(FALLBACK['text'])} "
            f"(pictures: {', '.join(FALLBACK['vision']) or os.environ.get('AI_VISION_MODEL') or 'none'})")
    free = MODEL.endswith(":free") or ("openrouter.ai" in API_BASE and MODEL in {m.get("id") for m in rows
                                                                                 if pick_free_model([m]) == m.get("id")})
    CALLS["max"] = int(os.environ.get("AI_MAX_CALLS") or (200 if free else 0))
    CALLS["gap"] = float(os.environ.get("AI_MIN_GAP") or (3.2 if free else 0))
    if CALLS["max"]:
        log(f"Model budget: at most {CALLS['max']} calls this run, one every {CALLS['gap']:g}s or more")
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
- uses: "Built with AI": creative and surprising things people built or did with AI. Four kinds: personal builds
  (one person or a small team making a surprising app, tool, game or agent), real-world impact (AI used seriously in
  science, medicine, law, engineering or a business, with results), weird and fun (strange experiments, art, agents left
  to run on their own), and robots and hardware (people wiring AI into robots, drones, cameras or devices).
  Favor finds that widen what a reader thinks AI can do. Keep=false for generic "AI wrapper" product launches,
  tutorials, prompt tips, listicles and plain developer libraries (those go to opensource if notable).

Rules:
- keep=false for anything not about AI or robotics, minor items (bug-fix-only releases, listicles, ads, deals, job posts), and low-substance social posts.
- If two candidates cover the same event, keep the one with the better source and set keep=false on the other.
- keep=false for a fine-tune, merge, distill, quantization or re-upload of another lab's model by a third party
  (for example "Swift-Qwen4-35B-A3B" from an unknown account), unless news outlets cover it as a release in its own right.
  A lab's own new versions and variants of its models are releases.
- Taste: like a well-run r/singularity or r/accelerate, but trustworthy. Favor the pace of AI progress: capability jumps,
  striking demos, benchmark records, forecasts and AGI timelines from credible people, and big-picture impact.
  Keep rumors, unsourced leaks, hype and engagement bait out (keep=false), and rank evidence-backed stories higher.
- The "hint" is the section the source usually belongs to; override it when the story fits another section better.
- importance: 1 to 5. Use the whole scale.
  5 = major news anyone following AI should know: a flagship model or product launch from a leading lab (OpenAI, Google,
      Anthropic, Meta, xAI, DeepSeek, Qwen, Mistral), a new version of a leading image, video, voice or music model
      (for example Kling, Veo, Sora, Runway, Midjourney, Seedance, Flux, ElevenLabs, Suno), a record-breaking result,
      a huge deal or a landmark ruling.
  4 = important news in its area. 3 = worth reading. 2 = niche. 1 = barely notable.
- title: a clear factual headline of at most 90 characters. For people posts, say who and the topic, like "Ethan Mollick on AI tutors".
- summary: 1 or 2 plain sentences: what happened and why it matters. Use only the given text; never invent details or numbers. No hype words.
- Write titles and summaries in English, even when the source is in another language. Leave no Chinese, Japanese
  or Korean characters in them: use a product's English name, or its name in pinyin or romanization.
- is_release: true only if the story announces a specific new model whose page probably lists benchmark results.
- model_name: for stories about a specific new model (section models), its short searchable name with version,
  like "Kling 4.5" or "Gemini 3 Pro"; otherwise "". Keep the family name ("Gemini Titanium", not "Titanium").
  One model only: when a story covers several, name the main one ("PixVerse V7", not "PixVerse V7 / Kling 4.5").
- modality: for section models, what the model makes or does: "text" (language, chat, coding, reasoning, vision-language),
  "image", "video", "audio" (speech, voice, music), "robotics" (robot foundation or control models), "3d" (3D and
  world models). "" for other sections. A new robot foundation model goes in models with modality robotics;
  robot hardware and robot demos stay in robotics.
- Track the frontier in every modality from any company, not only big labs: a startup's video, voice or robotics
  model that leads its field is as important as a big-lab release. Stories saying a model entered a leaderboard's
  top 10 are real signals; keep them when the model is notable.
- For section uses, importance means how surprising and mind-expanding the find is, not how big the company is.

Reply with only JSON:
{"items": [{"id": "...", "keep": true, "section": "models", "importance": 3, "title": "...", "summary": "...", "is_release": false, "model_name": "", "modality": ""}]}"""

NAMES_PROMPT = """You receive AI news headlines as JSON (with a summary, and sometimes the story's text). For each one
that is about a new AI model, give the model's short searchable name with its version, like "Kling 4.5" or
"Gemini 3 Pro". If the headline does not say the name, find it in the summary or text; if the story never names it,
use the maker and kind, like "Phonon TTS" or "Alibaba world model". Use "" only when the story is about no model.
Keep the family name ("Gemini Titanium", not "Titanium"), and give one model only: the main one.
Also give its modality: "text" (language, chat, coding, reasoning), "image", "video", "audio" (speech, voice, music),
"robotics" (robot foundation or control models) or "3d" (3D and world models).
Reply with only JSON: {"models": {"id1": {"name": "Kling 4.5", "modality": "video"}, "id2": {"name": "", "modality": "text"}}}"""

BUILD_PROMPT = """You receive a story about something a person or team built or did with AI: its title, short summary,
and the text of its page. Describe it for a reader who wants to understand what AI makes possible.
- kind: one of "build" (personal or small-team project), "impact" (serious real-world use with results),
  "weird" (strange, artistic or fun experiment), "hardware" (AI in robots, drones, cameras or devices).
- how: how it was made, at most 150 characters: which models, tools or hardware, team size, time taken, cost.
  Only facts stated in the text. "" if the text does not say.
- shows: one plain sentence of at most 150 characters on what this shows AI can now do (or where it still falls short).
  Base it on the text; no hype words.
Write in English. Reply with only JSON: {"kind": "build", "how": "", "shows": ""}"""

BENCH_PROMPT = """From the announcement text below, extract the benchmark results reported for the new model, and a few key facts.
Only use numbers and facts that appear in the text. Do not guess.
- benchmarks: at most 8, best-known benchmarks first. "name" is the benchmark's short name (at most 40 characters,
  like "SWE-bench Verified"), not a sentence. "value" exactly as written (for example "78.2%" or "1450"). "pct" is the number if the value is a percentage, otherwise null. "compare" is an optional short comparison stated in the text (for example "GPT-5: 74.1%"), or "".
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
    groups = None
    for attempt in (1, 2):  # a reply that is not valid JSON is asked again once
        try:
            groups = parse_json(chat(DEDUP_PROMPT, json.dumps(rows, ensure_ascii=False), max_tokens=12000)).get("groups", [])
            break
        except (RuntimeError, ValueError) as e:
            log(f"  duplicate check failed{' again' if attempt == 2 else ', asking again'}: {e}")
    if groups is None:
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


BROWSER_LOCK = threading.Lock()
BROWSER = {"opened": 0, "worked": 0, "off": bool(os.environ.get("NO_BROWSER"))}
MAX_RENDERS = 14
JS_SHELL_RE = re.compile(r"enable javascript|requires javascript|javascript is (?:disabled|required)|"
                         r"<div id=\"(?:root|app|__next|__nuxt)\">\s*</div>", re.I)


def visible_text_len(html_str):
    soup = BeautifulSoup(html_str, "html.parser")
    for tag in soup(["script", "style", "noscript", "template"]):
        tag.decompose()
    return len(re.sub(r"\s+", " ", (soup.body or soup).get_text(" ", strip=True)))


def render_html(url):
    """Some makers' pages (Kling, HappyOyster and other app-style sites) are empty until their JavaScript runs.
    Open those in headless Chromium, with its own unchanged user agent, and return (html, final_url) or None.
    Only for pages that answered normally: a site that turns the reader away (403, 429) is left alone."""
    if BROWSER["off"] or time.monotonic() - START > TIME_BUDGET:
        return None
    with BROWSER_LOCK:
        if BROWSER["opened"] >= MAX_RENDERS:
            return None
        BROWSER["opened"] += 1
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            BROWSER["off"] = True
            log("  Chromium is not installed, so pages that need JavaScript are read without it")
            return None
        try:
            with sync_playwright() as p:
                try:  # GitHub's runners come with Chrome; elsewhere use Playwright's own Chromium
                    b = p.chromium.launch(channel="chrome")
                except Exception:
                    b = p.chromium.launch()
                try:
                    pg = b.new_page(viewport={"width": 1280, "height": 1800})
                    pg.goto(url, wait_until="domcontentloaded", timeout=30000)
                    try:
                        pg.wait_for_load_state("networkidle", timeout=12000)
                    except Exception:
                        pass
                    for _ in range(3):  # pictures and videos further down load as the page scrolls
                        pg.mouse.wheel(0, 2500)
                        pg.wait_for_timeout(700)
                    html_str, final = pg.content(), pg.url
                finally:
                    b.close()
            BROWSER["worked"] += 1
            return html_str, final
        except Exception as e:
            log(f"  browser could not open {url[:70]}: {type(e).__name__}: {str(e)[:80]}")
            if "Executable doesn't exist" in str(e) or "playwright install" in str(e):
                BROWSER["off"] = True
            return None


def page_html(url, render=False):
    """The page's HTML and address. A model maker's page (render=True, or a known maker's site) that only fills
    in with JavaScript is opened in the browser."""
    try:
        r = HTTP.get(url, timeout=20)
    except requests.RequestException:
        return None
    if not r.ok or "html" not in r.headers.get("content-type", ""):
        return None
    html_str, base = r.text[:3_000_000], getattr(r, "url", url) or url
    host = urlsplit(base).netloc.lower()
    maker = (render or host.endswith(MAKER_HOSTS)) and not host.endswith(NEWS_HOSTS) and host != "huggingface.co"
    if maker and (visible_text_len(html_str) < 600 or JS_SHELL_RE.search(html_str[:200000])):
        got = render_html(base)
        if got and visible_text_len(got[0]) > visible_text_len(html_str):
            return got[0][:3_000_000], got[1]
    return html_str, base


def page_info(url, render=False):
    """Open an article page: text for benchmarks, embedded video and posts."""
    got = page_html(url, render)
    if not got:
        return None
    html_str, base = got
    soup = BeautifulSoup(html_str, "html.parser")
    img = None
    for attrs in ({"property": "og:image"}, {"name": "og:image"}, {"name": "twitter:image"}, {"property": "twitter:image"}):
        meta = soup.find("meta", attrs=attrs)
        img = clean_img(meta.get("content") if meta else None, base)
        if img:
            break
    for tag in soup(["script", "style", "nav", "footer", "header", "aside", "form"]):
        tag.decompose()
    body = soup.body or soup
    main = soup.find("article") or soup.find("main")
    if main is None or len(main.get_text(" ", strip=True)) < 0.4 * len(body.get_text(" ", strip=True)):
        main = body  # an <article> or <main> that holds only a teaser or a banner is not the page
    drawn = sum(1 for t in main.find_all("table") if has_scores(t.get_text(" ", strip=True))) \
        + sum(1 for f in main.find_all(["figure", "canvas"]) if f.name == "canvas" or f.find("svg"))
    for cell in main.find_all(["td", "th"]):
        cell.append(" | ")
    for row in main.find_all("tr"):
        row.append(" \u2028 ")  # a row break that survives the whitespace clean-up
    text = re.sub(r"\s+", " ", main.get_text(" ", strip=True)).replace("\u2028", "\n")
    media, seen_m = [], set()

    def add(kind, u):
        if u and u not in seen_m and sum(1 for m in media if m["t"] == kind) < {"yt": 4, "video": 4, "img": 8, "audio": 6}[kind]:
            seen_m.add(u)
            media.append({"t": kind, "u": u})
    for vid in YT_RE.findall(str(main)):
        add("yt", vid)
    for v in main.find_all("video"):
        for src in [v.get("src")] + [s_.get("src") for s_ in v.find_all("source")]:
            if src:
                u = urljoin(base, src)
                if u.startswith("https://") and re.search(r"\.(mp4|webm|mov)(\?|$)", u, re.I):
                    add("video", u)
                    break
    for au in main.find_all("audio"):
        for src in [au.get("src")] + [s_.get("src") for s_ in au.find_all("source")]:
            if src:
                u = urljoin(base, src)
                if u.startswith("https://") and re.search(r"\.(mp3|wav|ogg|m4a|flac|opus)(\?|$)", u, re.I):
                    add("audio", u)
                    break
    shots = []
    for im in main.find_all("img"):
        src = im.get("src") or im.get("data-src") or ""
        if src.startswith("data:"):
            src = im.get("data-src") or ""
        w = re.sub(r"\D", "", str(im.get("width") or "")) or "999"
        tiny = re.search(r"[-_=.?&](?:w|width)[-_=]?(\d{2,4})\b", src, re.I)
        if int(w) < 300 or (tiny and int(tiny.group(1)) < 300) or not good_pic(clean_img(src, base)):
            continue
        u, a = clean_img(src, base), im.find_parent("a", href=True)
        to = urlsplit(urljoin(base, a["href"])) if a else None
        if to and to.netloc == urlsplit(base).netloc and to.path.rstrip("/") != urlsplit(base).path.rstrip("/") \
                and not re.search(r"\.(?:png|jpe?g|webp|gif|avif)$", to.path, re.I):
            continue  # the cover of another article on the site
        if u not in seen_m:
            seen_m.add(u)
            shots.append({"t": "img", "u": u, "c": 1} if chart_on_page(im, u) else {"t": "img", "u": u})
    media += sorted(shots, key=lambda m: not m.get("c"))[:8]  # charts sit far down the page: they keep their place
    yt = YT_RE.search(html_str)
    tw = TWEET_RE.search(html_str)
    links = []
    for a in main.find_all("a", href=True)[:300]:
        href = urljoin(base, a["href"])
        if href.startswith("https://") and urlsplit(href).netloc != urlsplit(base).netloc:
            links.append((href, a.get_text(" ", strip=True)[:80]))
    return {"text": text[:150000], "yt": yt.group(1) if yt else None, "img": img, "media": media, "links": links, "drawn": drawn,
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


CHART_PROMPT = """You see pictures from the launch page of a new AI model. If a picture is a benchmark chart or
table, read the results of the new model from it. Only report numbers you can read clearly in the picture; never guess
or estimate a bar's height. If no picture shows benchmark results, reply {"benchmarks": [], "facts": []}.
- benchmarks: at most 8, best-known first. "value" exactly as printed (for example "78.2" or "78.2%"). "pct" is the
  number when the benchmark is a percentage or a 0-100 score, otherwise null. "compare": the best other model in the
  same chart with its number, like "GPT-5: 74.1", or "".
- facts: [].
- picture: the number of the picture you read them from (1 is the first), or null.
Reply with only JSON: {"benchmarks": [{"name": "", "value": "", "pct": null, "compare": ""}], "facts": [], "picture": null}"""
CHART_RE = re.compile(r"(?<![a-z])(?:bench|benchmark\w*|scores?|elo|evals?|evaluations?|leaderboards?|charts?|performance|perf|"
                      r"[a-z]+bench|metrics?|radar|tables?|accuracy|win[-_ ]?rates?|pass@\d+)(?![a-z])", re.I)
NOT_CHART_RE = re.compile(r"workbench|pric(?:e|es|ing)\b|architecture|kv[-_ ]?cache|screenshot|seating|time[-_ ]?table", re.I)


def is_chart(url="", said=""):
    """A benchmark chart or table, by its file name or by what the page says about it (alt text, caption). Many
    makers' picture addresses are only a random id, so the words around the picture count as much as its name."""
    name = unquote(urlsplit(url).path.rsplit("/", 1)[-1])
    words = name + " " + (said or "")
    return bool((CHART_RE.search(words) or re.search(r"(?<![a-z])results?(?![a-z])", name, re.I))
                and not NOT_CHART_RE.search(words))


def chart_on_page(im, url):
    """Is this <img> a benchmark chart? Its name, alt text and caption decide; with none of those, the short title
    right above it or the section it is in."""
    fig = im.find_parent("figure")
    cap = fig.find("figcaption") if fig else None
    said = " ".join([im.get("alt") or "", cap.get_text(" ", strip=True)[:200] if cap else ""]).strip()
    if is_chart(url, said):
        return True
    if said:
        return False
    head = im.find_previous(["h1", "h2", "h3", "h4"])
    above = im.find_previous(string=lambda t: len(t.strip()) > 3)
    title = (above or "").strip()
    return bool((head and head.name != "h1" and is_chart("", head.get_text(" ", strip=True)[:80]))
                or (len(title) <= 60 and is_chart("", title)))


def as_data_url(url):
    """Download a picture for the model to look at (it may not be able to fetch it itself)."""
    if url.startswith(CHART_BASE):  # taken by this job, maybe minutes ago: it is on disk before it is on the site
        f = CHART_DIR / url.rsplit("/", 1)[-1]
        return "data:image/webp;base64," + base64.b64encode(f.read_bytes()).decode() if f.is_file() else None
    try:
        r = HTTP.get(url, timeout=20)
        if not r.ok or len(r.content) > 6_000_000:
            return None
    except requests.RequestException:
        return None
    head = r.content[:12]  # some hosts (Google's storage) label pictures as plain files: look at the bytes
    kind = ("image/png" if head.startswith(b"\x89PNG") else "image/jpeg" if head.startswith(b"\xff\xd8")
            else "image/gif" if head.startswith(b"GIF8") else "image/webp" if head[:4] == b"RIFF" and head[8:12] == b"WEBP"
            else None)
    if not kind:
        return None
    return f"data:{kind};base64," + base64.b64encode(r.content).decode()


def chart_scores(name, urls, charts=()):
    """Benchmark scores read from launch pictures, for releases that publish them only as a chart.
    charts: the addresses already known to be charts. Returns (bench, picture url or None) or ([], None)."""
    known = lambda u: u in charts or is_chart(u)  # noqa: E731
    urls = sorted(dict.fromkeys(urls), key=lambda u: not known(u))[:4]
    pics = [(u, d) for u in urls for d in [as_data_url(u)] if d][:3]
    log(f"  charts for {name}: downloaded {len(pics)} of {len(urls)} pictures ({', '.join(u.rsplit('/', 1)[-1][:40] for u, _ in pics)})")
    if not pics:
        return [], None
    try:
        data = parse_json(chat(CHART_PROMPT, f"The new model is {name}. Report only its own results.",
                               max_tokens=4000, images=[d for _, d in pics]))
    except (RuntimeError, ValueError) as e:
        log(f"  chart reading failed for {name}: {e}")
        return [], None
    bench = []
    for b in data.get("benchmarks", [])[:8]:
        nm, value = str(b.get("name", "")).strip()[:70], str(b.get("value", "")).strip()[:20]
        if not nm or not re.search(r"\d", value):
            continue
        pct = b.get("pct")
        pct = float(pct) if isinstance(pct, (int, float)) and 0 <= pct <= 100 else None
        bench.append({"name": nm, "value": value, "pct": pct, "vs": str(b.get("compare") or "")[:70]})
    # the picture shown as "the chart" is the one the scores came from, never just the first one on the page
    n = data.get("picture")
    if isinstance(n, int) and not isinstance(n, bool) and 1 <= n <= len(pics):
        pic = pics[n - 1][0]
    else:
        pic = pics[0][0] if len(pics) == 1 or known(pics[0][0]) else None
    return bench, (pic if bench else None)


def build_notes(title, summary, text):
    data = parse_json(chat(BUILD_PROMPT, json.dumps(
        {"title": title, "summary": summary, "page": text[:8000]}, ensure_ascii=False), max_tokens=4000))
    kind = data.get("kind") if data.get("kind") in ("build", "impact", "weird", "hardware") else "build"
    return {"k": kind, "how": str(data.get("how") or "").strip()[:160], "sh": str(data.get("shows") or "").strip()[:160]}


def add_notes(item, text):
    """Fill kind / how / shows on a 'Built with AI' story; never fails the run."""
    try:
        item.update({k: v for k, v in build_notes(item["t"], item.get("s", ""), text).items() if v})
    except (RuntimeError, ValueError) as e:
        log(f"  build notes failed for {item['u']}: {e}")
    item.setdefault("k", "build")


# ---------------------------------------------------------------- repair pass helpers
# Every run goes back over recent stories, new and old, and fills in what is missing. Each kind of fix keeps its
# own try counter on the story, so a gap is retried on later runs and given up on only after several tries.

LINK_SKIP = ("twitter.com", "x.com", "facebook.com", "linkedin.com", "reddit.com", "instagram.com", "threads.net",
             "t.co", "bsky.app", "news.google.com", "apple.com/app", "play.google.com", "youtube.com", "youtu.be")
QUANT_RE = re.compile(r"gguf|awq|gptq|mlx|bnb|\d-?bits?\b|fp8|n?v?fp4|mxfp4|int[48]|exl\d|quant|unsloth|lmstudio|bartowski|onnx|"
                      r"abliterat|uncensor|heretic|lora\b", re.I)
SCORE_RE = re.compile(r"\d{1,3}(?:\.\d+)?\s?%|\bElo\b|benchmark|MMLU|GPQA|SWE-?bench|AIME|LiveCodeBench|HumanEval|"
                      r"Arena|leaderboard|\bWER\b|\bFID\b|VBench|Terminal-?Bench|HLE\b|BrowseComp|MATH-?500|tau-?bench", re.I)
BADGE_RE = re.compile(r"shields\.io|badge|logo|icon|avatar|\.svg(\?|$)|emoji|button|discord|wechat|twitter|picsum\.photos|"
                      r"placeholder|unsplash\.com|/social/|sprite|favicon", re.I)


TABLE_ROW_RE = re.compile(r"(?m)^\s*\|.*\|")
IMG_SRC_RE = re.compile(r"(?:src=|\]\()[\"']?([^\"') ]+)")


def score_excerpt(pages, name, limit=16000):
    """The parts of the pages where the scores are (tables are often far down a model card), plus each page's start."""
    parts = []
    for p_ in pages:
        t = p_["text"]
        hits = [m.start() for m in SCORE_RE.finditer(t)]
        hits += [m.start() for m in re.finditer(r"(?m)^.*\|.*\d.*\|", t)]  # table rows with numbers
        size, chosen = 2500, []
        if hits:
            starts = range(0, max(1, len(t) - size // 2), size // 2)
            dens = sorted(((sum(1 for h in hits if a <= h < a + size), a) for a in starts), reverse=True)
            for n, a in dens:
                if n < 3 or len(chosen) >= 6:
                    break
                if all(abs(a - b) >= size for b in chosen):
                    chosen.append(a)
        chunks = [t[:1500]] + [t[a: a + size] for a in sorted(chosen)]
        parts.append(f"--- From {p_.get('url', 'the page')}:\n" + "\n[...]\n".join(chunks))
    head = (f"The new model is {name}. Report only results of {name} itself. In a table that compares several "
            f"models, read the column or row of {name}; put another model's number only in 'compare'.\n\n")
    return head + "\n\n".join(parts)[:limit]


def official(url, item):
    """A page from the maker: its Hugging Face card, GitHub, or the site the release links to (not a news site)."""
    host = urlsplit(url or "").netloc.lower().removeprefix("www.")
    maker = re.sub(r"[^a-z]", "", (item.get("mn") or "").split()[0].split("-")[0].lower()) if item.get("mn") else ""
    if not host or host.endswith(NEWS_HOSTS):
        return False
    title = re.sub(r"[^a-z0-9]", "", plain(item.get("t", "")))
    named = any(len(lab) >= 5 and lab in title for lab in host.split(".")[:-1]
                if lab not in ("blog", "news", "www", "research", "developer", "docs"))  # 'steelmanlabs' in the headline
    return (host in ("huggingface.co", "github.com", "arxiv.org") or host.endswith(MAKER_HOSTS) or named
            or (len(maker) >= 3 and maker[:5] in host.replace(".", "")) or url == item.get("lk"))


MAKER_HOSTS = ("openai.com", "anthropic.com", "blog.google", "deepmind.google", "research.google", "ai.google.dev",
               "cloud.google.com", "ai.meta.com", "mistral.ai", "x.ai", "qwenlm.github.io", "qwen.ai", "alibabacloud.com",
               "deepseek.com", "nvidia.com", "microsoft.com", "amazon.science", "aws.amazon.com", "apple.com",
               "moonshot.ai", "moonshot.cn", "z.ai", "zhipuai.cn", "minimax.io", "minimaxi.com", "bytedance.com",
               "seed.bytedance.com", "klingai.com", "kling.ai", "runwayml.com", "lumalabs.ai", "elevenlabs.io",
               "suno.com", "udio.com", "bfl.ai", "ideogram.ai", "midjourney.com", "stability.ai", "physicalintelligence.company",
               "pi.website", "figure.ai", "1x.tech", "thinkingmachines.ai", "ai2.org", "allenai.org", "cohere.com",
               "github.io", "bigmodel.cn", "hailuoai.com", "hailuoai.video", "volcengine.com", "doubao.com",
               "tongyi.aliyun.com", "hunyuan.tencent.com", "tencent.com", "stepfun.com", "baichuan-ai.com", "sensetime.com",
               "kuaishou.com", "vidu.com", "shengshu.com", "unitree.com", "agibot.com", "xiaomi.com", "ai.baidu.com", "yiyan.baidu.com",
               "modelscope.cn", "meituan.com", "iflytek.com")


NEWS_HOSTS = ("techcrunch.com", "theverge.com", "wired.com", "arstechnica.com", "venturebeat.com", "reuters.com",
              "bloomberg.com", "fortune.com", "cnbc.com", "forbes.com", "businessinsider.com", "zdnet.com", "engadget.com",
              "siliconangle.com", "technode.com", "pandaily.com", "the-decoder.com", "marktechpost.com", "yahoo.com",
              "medium.com", "substack.com", "wikipedia.org", "reddit.com", "aiweekly.co", "testingcatalog.com",
              "qbitai.com", "infoq.cn", "leiphone.com", "scmp.com", "chinatalk.media", "36kr.com", "jiqizhixin.com")


JUNK_PIC_RE = re.compile(
    r"headshot|testimonial|author|portrait|avatar|profile|team[-_]|staff|byline|shutterstock|gettyimages|istock|"
    r"adobestock|stock[-_]photo|advert|banner[-_]ad|sponsor|newsletter|subscribe|placeholder|picsum\.photos|unsplash\.com|"
    r"/social/|sprite|favicon|logo|icon|badge|emoji|button|\.svg(\?|$)|"
    r"-\d{2,3}x\d{2,3}\.(?:jpe?g|png|webp|gif)|"            # WordPress thumbnails like photo-256x144.jpg
    r"[-_=.?&/](?:w|width|h|height)[-_=/]?(?:[1-9]\d|[12]\d\d)(?:\b|[^0-9])", re.I)  # width=100, -w200, height-180


def good_pic(url):
    """A picture worth showing as a launch picture (not a thumbnail, headshot, logo or stock photo)."""
    return bool(url) and url.startswith("https://") and not JUNK_PIC_RE.search(url)


def tidy_gal(gal):
    """Launch media without junk, charts first, at most 10."""
    seen_ = {}
    for m in gal or []:
        if m["t"] == "img" and not good_pic(m["u"]):
            continue
        m = seen_.setdefault(m["u"], dict(m)) | m  # the same picture found twice keeps its chart mark
        if m["t"] == "img" and not m.get("c") and is_chart(m["u"]):
            m["c"] = 1
        seen_[m["u"]] = m
    charts = [m for m in seen_.values() if m.get("c")][:6]  # charts never push the videos out
    rest = sorted((m for m in seen_.values() if not m.get("c")), key=lambda m: m["t"] == "img")
    return (charts + rest)[:10]


# ---------------------------------------------------------------- benchmark tables and charts drawn by the page itself
# Many makers (Anthropic, OpenAI, model cards) publish no picture of their benchmarks: the page draws them as tables
# and SVG charts. Those are photographed in the browser and saved with the site, in docs/charts.
CHART_DIR = FEED.parent / "charts"
_owner, _, _repo = os.environ.get("GITHUB_REPOSITORY", "ACosmicCake/ai-news").partition("/")
CHART_BASE = f"https://{_owner.lower()}.github.io/{_repo}/docs/charts/"
MAX_SHOT_PAGES = 8   # pages opened per run
SHOT_VERSION = 2     # raise this after improving the pictures: every release is then taken again
SHOTS = {}           # page address -> pictures taken (two stories about one launch share them)
PICK_CHARTS_JS = r"""
() => {
  const BENCH = /(^|[^a-z])(bench|benchmarks?|[a-z]+-?bench|scores?|elo|evals?|evaluations?|leaderboards?|accuracy|win[- ]rate|pass@\d|intelligence index|mmlu|gpqa|swe-|aime|hle|arena|wer|fid|error rate|success rate)(?![a-z])/i;
  const NOT = /(^|[^a-z])(pric(e|es|ing)|per million tokens|\/ ?mtok|context window|changelog|release notes|license)(?![a-z])/i;
  const txt = e => ((e.innerText || e.textContent || '') + '').replace(/\s+/g, ' ').trim();
  const css = document.createElement('style');
  css.textContent = '*,*::before,*::after{animation-duration:0s!important;animation-delay:0s!important;transition:none!important}';
  document.head.append(css);
  for (const e of document.querySelectorAll('body *')) {
    const p = getComputedStyle(e).position;
    if (p === 'fixed') e.style.setProperty('display', 'none', 'important');
    else if (p === 'sticky') e.style.setProperty('position', 'static', 'important');
  }
  const heads = [...document.querySelectorAll('h1,h2,h3,h4')];
  const headOf = e => { let r = null; for (const h of heads) { if (h.compareDocumentPosition(e) & 4) r = h; else break; } return r && r.tagName !== 'H1' ? txt(r).slice(0, 90) : ''; };
  const size = e => e.getBoundingClientRect();
  const out = [];
  for (const e of document.querySelectorAll('table,figure,svg,canvas,[role="img"],[role="figure"],[class*="chart" i]')) {
    if (e.closest('nav,footer,header,aside,button,a,[hidden]') || out.some(o => o.contains(e))) continue;
    if (e.querySelector('video,iframe')) continue;
    let box = e.closest('figure') || e;
    if (box.querySelector('video,iframe') || [...box.querySelectorAll('img')].some(i => size(i).width > 250)) continue;
    if (box === e && e.tagName !== 'TABLE') {   // take the title and the legend around a bare chart along
      for (let n = 0; n < 5; n++) {
        const p = box.parentElement;
        if (!p || /^(MAIN|ARTICLE|SECTION|BODY)$/.test(p.tagName) || size(p).height > size(box).height + 200) break;
        box = p;
      }
    }
    const r = size(box);
    if (r.width < 280 || r.height < 120 || r.height > 3000) continue;
    const t = txt(box), cap = box.querySelector('figcaption,caption'), nums = (t.match(/\d+(\.\d+)?/g) || []).length;
    const title = [cap ? txt(cap) : '', e.getAttribute('aria-label') || ''].join(' ').trim(), head = headOf(box);
    if (NOT.test(title + ' ' + head) || NOT.test(t.slice(0, 160))) continue;
    if (e.tagName === 'CANVAS' ? !BENCH.test(title + ' ' + head) : nums < 5 || !BENCH.test(title + ' ' + head + ' ' + t)) continue;
    // a chart has numbers standing alone (axis marks, bar labels); an architecture diagram has not
    if (/^(svg|figure|div)$/i.test(e.tagName) && !box.querySelector('table')
        && [...box.querySelectorAll('*')].filter(x => !x.children.length && /^[-+~$]?\d[\d.,]*\s?[%x×kKMB]?$/.test((x.textContent || '').trim())).length < 4) continue;
    // a diagram that only mentions a score is no chart: without a telling title it needs real measurements
    if (e.tagName !== 'TABLE' && !BENCH.test(title + ' ' + head) && (t.match(/\d+(\.\d+)?\s?%|\d+\.\d+/g) || []).length < 6) continue;
    if (e.tagName === 'TABLE' && (e.rows.length < 3 || nums < 6)) continue;
    const cols = [...box.querySelectorAll('thead th, tr:first-child th, tr:first-child td')].map(txt).filter(Boolean);
    for (let i = out.length; i--;) if (box.contains(out[i])) out.splice(i, 1);
    box.dataset.shotLabel = [[...new Set(cols)].join(', ').slice(0, 110), title || (cols.length ? '' : t.slice(0, 80))].filter(Boolean).join(': ').slice(0, 160);
    out.push(box);
    if (out.length >= 6) break;
  }
  out.forEach((b, n) => { b.dataset.shot = n; });
  return out.map(b => b.dataset.shotLabel);
}"""
# right before each picture: show a wide table whole, and hide whatever lies on top (cookie notices, chat buttons)
CLEAR_VIEW_JS = r"""
box => {
  let wide = box.scrollWidth;
  const free = e => {   // fades and clips at the edge of a scroll box would cut the last columns off
    for (const k of ['mask-image', '-webkit-mask-image', 'clip-path', 'contain']) e.style.setProperty(k, 'none', 'important');
  };
  for (let p = box; p && p !== document.documentElement; p = p.parentElement) free(p);
  box.querySelectorAll('div,span,figure,table').forEach(free);
  for (const e of [box, ...box.querySelectorAll('*')]) {
    if (e.clientWidth && e.scrollWidth > e.clientWidth + 4 && /auto|scroll|hidden/.test(getComputedStyle(e).overflowX)) {
      wide = Math.max(wide, e.scrollWidth); e.style.setProperty('overflow', 'visible', 'important');
    }
  }
  if (wide > box.clientWidth + 4 && wide < 2200) {
    box.style.setProperty('min-width', wide + 'px', 'important');
    for (let p = box.parentElement; p; p = p.parentElement) p.style.setProperty('overflow', 'visible', 'important');
  }
  for (let p = box.parentElement; p && p !== document.body; p = p.parentElement)
    if (p.scrollWidth > p.clientWidth + 1) p.style.setProperty('overflow', 'visible', 'important');
  const r = box.getBoundingClientRect();
  for (let pass = 0; pass < 4; pass++) {
    let hid = 0;
    for (let x = 1; x < 12; x++) for (let y = 1; y < 24; y++) {
      const e = document.elementFromPoint(r.left + r.width * x / 12, r.top + r.height * y / 24);
      if (!e || e === document.documentElement || e === document.body || box.contains(e) || e.contains(box)) continue;
      let top = e;
      while (top.parentElement && !top.parentElement.contains(box)) top = top.parentElement;
      top.style.setProperty('display', 'none', 'important'); hid++;
    }
    if (!hid) break;
  }
}"""
TO_WEBP_JS = r"""
async src => {
  const i = new Image(); i.src = src; await i.decode();
  const k = Math.min(1, 1800 / i.width), c = document.createElement('canvas');
  c.width = Math.round(i.width * k); c.height = Math.round(i.height * k);
  c.getContext('2d').drawImage(i, 0, 0, c.width, c.height);
  return c.toDataURL('image/webp', 0.82);
}"""


def photograph_charts(url):
    """See take_charts. A browser that crashed on a heavy page gets one more try, at normal sharpness."""
    with BROWSER_LOCK:
        best = None
        for sharp in (2, 1.5):
            if url not in SHOTS and not BROWSER["off"]:
                crashed, got = take_charts(url, sharp)
                best = max(best or [], got or [], key=len) or got
                if not crashed:
                    SHOTS[url] = got
        return SHOTS.setdefault(url, best)


def take_charts(url, sharp):
    """Open a maker's page and save a picture of each benchmark table or chart it draws. Returns gallery entries,
    or None when the page could not be opened (a site that turns the reader away is left alone), after whether the browser crashed."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        BROWSER["off"] = True
        return False, None
    got = []
    try:
        with sync_playwright() as p:
            try:
                b = p.chromium.launch(channel="chrome")
            except Exception:
                b = p.chromium.launch()
            try:
                # a narrow desktop window: the text in the pictures stays readable on a phone
                ctx = b.new_context(viewport={"width": 1280 if "huggingface.co" in url else 900, "height": 1200}, device_scale_factor=sharp,
                                    color_scheme="light", reduced_motion="reduce")
                pg = ctx.new_page()
                r = pg.goto(url, wait_until="domcontentloaded", timeout=30000)
                if r is None or not r.ok:
                    log(f"  charts: {url[:80]} answered {r.status if r else 'nothing'}")
                    return False, None
                try:
                    pg.wait_for_load_state("networkidle", timeout=8000)
                except Exception:
                    pass
                for _ in range(14):  # charts are often drawn only when they scroll into view
                    pg.mouse.wheel(0, 1500)
                    pg.wait_for_timeout(180)
                labels = pg.evaluate(PICK_CHARTS_JS)
                blank = ctx.new_page() if labels else None
                for n, label in enumerate(labels):
                    el = pg.query_selector(f'[data-shot="{n}"]')
                    if not el:
                        continue
                    el.scroll_into_view_if_needed(timeout=5000)
                    pg.wait_for_timeout(350)
                    el.evaluate(CLEAR_VIEW_JS)
                    png = el.screenshot(timeout=10000)
                    data = blank.evaluate(TO_WEBP_JS, "data:image/png;base64," + base64.b64encode(png).decode())
                    name = hashlib.sha1(f"{SHOT_VERSION}|{url}|{n}|{label}".encode()).hexdigest()[:16] + ".webp"
                    CHART_DIR.mkdir(parents=True, exist_ok=True)
                    (CHART_DIR / name).write_bytes(base64.b64decode(data.split(",", 1)[1]))
                    got.append({"t": "img", "u": CHART_BASE + name, "c": 1, "a": label})
            finally:
                b.close()
    except Exception as e:
        log(f"  charts: could not photograph {url[:80]}: {type(e).__name__}: {str(e)[:80]}")
        if "Executable doesn't exist" in str(e):
            BROWSER["off"] = True
            return False, None
        return True, got
    return False, got


def release_pages(i):
    """The maker's own pages about this release: what the story links to, then what its other sources link to."""
    own = [u for u in (i.get("lk"), i["u"], None if i.get("bimg") else i.get("bsrc")) if u]
    return own, [u for u in dict.fromkeys(own + [m.get("u") or "" for m in i.get("more") or []])
                 if u and official(u, i) and not any(h in u for h in NO_PAGE) and "arxiv.org" not in u
                 and not re.search(r"\.pdf(\?|$)", u, re.I)][:4]


def capture_charts(items):
    """Every release whose maker's page reports benchmarks gets them as pictures. Tried three times; a page that
    has scores but gave no picture is listed by the site's own check (cx), so a new page design is noticed."""
    for i in items:
        if "cs" in i and i.get("sv", 1) < SHOT_VERSION:
            del i["cs"]
    todo = [i for i in items if i["c"] == "models" and i.get("mn") and not generic_name(i["mn"]) and i.get("cs", 0) < 3]
    todo.sort(key=lambda i: (i.get("cs", 0), -i["imp"], i["d"]))
    todo = todo[:40]
    if not todo or BROWSER["off"]:
        return

    def read(i):
        try:
            own, urls = release_pages(i)
            out, pics = [], []
            for u in urls:
                info = page_info(u)
                if info and (u in own or names_model(info["text"][:30000], i["mn"])):
                    pics += [m for m in info["media"] if m.get("c")]
                    if info.get("drawn") or has_scores(info["text"]):
                        out.append(u)
            return i, out, pics
        except Exception as e:  # one story must never stop the run
            log(f"  charts: {i['mn']}: {type(e).__name__}: {e}")
            return i, [], []
    with ThreadPoolExecutor(max_workers=8) as pool:
        found = list(pool.map(read, todo))
    opened, taken = 0, 0
    for i, urls, pics in found:
        shots, seen_all = [], True
        for u in urls if len(pics) < 3 else []:  # a page with its own chart pictures needs none taken
            if u not in SHOTS:
                if opened >= MAX_SHOT_PAGES or time.monotonic() - START > TIME_BUDGET + 300:
                    seen_all = False
                    continue
                opened += 1
            shots += photograph_charts(u) or []
        if not seen_all and not shots:
            continue  # its turn comes in the next run
        i["cs"], i["sv"] = 3 if shots or len(pics) >= 3 else i.get("cs", 0) + 1, SHOT_VERSION
        taken += len(shots)
        if shots or pics:  # the maker's own pictures first; pictures taken earlier make way for the new ones
            keep = [m for m in i.get("gal") or [] if not m["u"].startswith(CHART_BASE)]
            i["gal"] = tidy_gal(pics + shots + keep)
        if urls and not any(m.get("c") for m in i.get("gal") or []):
            i["cx"] = 1
        else:
            i.pop("cx", None)
    log(f"Benchmark tables and charts: opened {opened} maker pages, {taken} pictures ({elapsed()})")


def prune_charts(items):
    """Drop saved chart pictures that no story shows any more."""
    used = {m["u"].rsplit("/", 1)[-1] for i in items for m in i.get("gal") or [] if m["u"].startswith(CHART_BASE)}
    for f in CHART_DIR.glob("*.webp") if CHART_DIR.is_dir() else []:
        if f.name not in used:
            f.unlink()


def generic_name(name):
    """'Moonshot AI model': a story about a maker, not a release that scores and pictures can be looked up for."""
    return bool(re.search(r"\bmodels?$", name or "", re.I))


def has_scores(text):
    """Text that probably reports benchmark results."""
    return len(SCORE_RE.findall(text or "")) >= 3


def naming_links(links, words, limit=3):
    """Outside links (blog, model card, launch page) whose address or text names the model."""
    out = []
    for href, label in links or []:
        hay = plain(href + " " + label)
        flat = re.sub(r"[^a-z0-9]", "", hay)
        if not words or not has_words(hay, words[:1]) or any(d in href for d in LINK_SKIP):
            continue
        if len(words) > 1 and re.sub(r"[^a-z0-9]", "", words[1]) not in flat:
            continue  # the version must match too (a link to Kling 2.1 is no help for Kling 4.5)
        if href not in out:
            out.append(href)
        if len(out) >= limit:
            break
    return out


def names_model(text, name):
    """A page found by web search names the model: its first two name words side by side ('moss live', 'kling 4.5'),
    with the version number shortly after when the name has one. So moss.com (an energy firm) is not the page for
    MOSS-Live 1.1, and seed.game is not the page for Seed-World 1.0."""
    words = search_words(name)
    if not words:
        return False
    low = " " + plain(text) + " "
    pat = r"(?<![a-z0-9.])" + r"\s+".join(re.escape(w) for w in words[:2]) + r"(?![a-z0-9])"
    vers = [w for w in words[2:] if re.fullmatch(r"\d+(?:\.\d+)?", w)]
    return any(all(re.search(r"(?<![0-9.])" + re.escape(v) + r"(?![0-9])", low[m.end(): m.end() + 16]) for v in vers)
               for m in re.finditer(pat, low))


def version_numbers(text):
    return set(re.findall(r"\d+(?:\.\d+)?", plain(text)))


def other_version(name, repo):
    """'deepseek-ai/DeepSeek-V4.1-Flash-1017' is not the page for 'DeepSeek Flash' (or 'DeepSeek V4.1 Flash 1214'):
    its name has version numbers the model name doesn't."""
    return bool(version_numbers(repo.split("/")[-1]) - version_numbers(name))


def hf_model_card(item):
    """The model's own Hugging Face card (the original, not a quantized copy): its text and pictures."""
    words = search_words(item.get("mn") or "")
    if not words:
        return None
    repo = None
    for u in (item.get("u", ""), item.get("lk") or ""):
        m = re.match(r"https://huggingface\.co/(?!spaces/|papers/|blog/|datasets/|api/)([\w.-]+/[\w.-]+)", u)
        if m and app_matches(m.group(1), words) and not QUANT_RE.search(m.group(1)):
            repo = m.group(1)
            break
    try:
        if not repo:
            r = HTTP.get("https://huggingface.co/api/models", timeout=20,
                         params={"search": words[0], "sort": "likes", "direction": -1, "limit": 60})
            ids = [x.get("id") or x.get("modelId") for x in (r.json() if r.ok else [])]
            ids = [i for i in ids if i and app_matches(i, words) and not QUANT_RE.search(i)
                   and not other_version(item["mn"], i)]
            if not ids:
                return None
            repo = ids[0]
        r = HTTP.get(f"https://huggingface.co/{repo}/raw/main/README.md", timeout=20)
        if not r.ok:
            return None
    except (requests.RequestException, ValueError, AttributeError, TypeError):
        return None
    front = re.match(r"\A---\n(.*?)\n---\s*\n", r.text, flags=re.S)
    md = r.text[front.end():] if front else r.text
    md = md[:150000] + ("\n\nEvaluation results listed in the card's metadata:\n" + front.group(1)[:20000]
                        if front and "model-index" in front.group(1) else "")
    media, base = [], f"https://huggingface.co/{repo}/resolve/main/"
    pics = [(src, alt) for alt, src in re.findall(r"!\[([^\]]*)\]\(\s*([^)\s]+)", md)]
    for tag in re.findall(r"<img[^>]+>", md, re.I):
        src, alt = (re.search(rf"\b{k}=[\"']([^\"']+)", tag, re.I) for k in ("src", "alt"))
        if src:
            pics.append((src.group(1), alt.group(1) if alt else ""))
    for src, alt in pics:
        u = urljoin(base, src)
        if u.startswith("https://") and not BADGE_RE.search(u) and u not in [m["u"] for m in media]:
            media.append({"t": "img", "u": u, "c": 1} if is_chart(u, alt) else {"t": "img", "u": u})
    media.sort(key=lambda m: not m.get("c"))
    media = media[:8]
    for vid in YT_RE.findall(md):
        if {"t": "yt", "u": vid} not in media:
            media.append({"t": "yt", "u": vid})
    text = re.sub(r"</t[dh]>", " | ", md, flags=re.I)          # HTML tables keep one row per line
    text = re.sub(r"</tr>|<br\s*/?>", "\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\n\s*\n+", "\n", re.sub(r"[ \t]+", " ", text))
    links = [(u, label[:80]) for label, u in re.findall(r"\[([^\]]*)\]\((https://[^)\s]+)\)", md)]
    links += [(u, "") for u in re.findall(r"<a[^>]+href=[\"'](https://[^\"']+)", md, re.I)]
    return {"text": text[:150000], "media": media[:10], "links": links[:200], "img": None, "yt": None,
            "tweet": None, "url": f"https://huggingface.co/{repo}"}


def news_pages(name, limit=3):
    """Articles about the model from a Google News search, for releases whose own story had no numbers."""
    r = get("https://news.google.com/rss/search", "Google News (for release details)",
            params={"q": f'"{name}" when:21d', "hl": "en-US", "gl": "US", "ceid": "US:en"})
    if r is None:
        return []
    status.pop("Google News (for release details)", None)
    out = []
    for e in feedparser.parse(r.content).entries[:6]:
        real = decode_google_news(e.link)
        if not real or any(h in real for h in NO_PAGE):
            continue
        info = page_info(real)
        if info:
            info["url"] = real
            out.append(info)
        if len(out) >= limit:
            break
    return out


LOCK = threading.Lock()
WEB_SEARCHES = {True: 0, False: 0}


def web_search(query, limit=8):
    """Result links for a web search, with no key: Bing's RSS results, else DuckDuckGo's plain HTML page."""
    name = "Web search (for official pages)"
    out = []
    try:
        r = HTTP.get("https://www.bing.com/search", params={"q": query, "format": "rss", "count": 20}, timeout=20)
        if r.ok:
            out = [e.link for e in feedparser.parse(r.content).entries if str(e.get("link", "")).startswith("https://")]
    except requests.RequestException:
        pass
    if not out:
        for url in ("https://html.duckduckgo.com/html/", "https://lite.duckduckgo.com/lite/"):
            try:
                r = HTTP.get(url, params={"q": query}, timeout=20)
            except requests.RequestException:
                continue
            for a in BeautifulSoup(r.text, "html.parser").find_all("a", href=True):
                m = re.search(r"[?&]uddg=([^&]+)", a["href"])
                u = requests.utils.unquote(m.group(1)) if m else a["href"]
                if u.startswith("https://") and "duckduckgo.com" not in u and u not in out:
                    out.append(u)
            if out:
                break
    with LOCK:
        WEB_SEARCHES[bool(out)] += 1
        status[name] = (f"ok: {WEB_SEARCHES[True]} of {sum(WEB_SEARCHES.values())} searches answered" if WEB_SEARCHES[True]
                        else "failed: no results (search engines refused)")
    return out[:limit]


def bsky_post(url):
    """A Bluesky post's linked page and first picture, read from Bluesky's public API."""
    m = re.match(r"https://bsky\.app/profile/([^/]+)/post/(\w+)", url)
    if not m:
        return None
    try:
        did = m.group(1)
        if not did.startswith("did:"):
            r = HTTP.get("https://public.api.bsky.app/xrpc/com.atproto.identity.resolveHandle",
                         params={"handle": did}, timeout=15)
            did = r.json().get("did") if r.ok else None
        if not did:
            return None
        r = HTTP.get("https://public.api.bsky.app/xrpc/app.bsky.feed.getPosts", timeout=15,
                     params={"uris": f"at://{did}/app.bsky.feed.post/{m.group(2)}"})
        posts = r.json().get("posts", []) if r.ok else []
    except (requests.RequestException, ValueError):
        return None
    if not posts:
        return None
    embed = posts[0].get("embed") or {}
    media = embed.get("media") or embed
    ext = embed.get("external") or media.get("external") or {}
    pics = media.get("images") or []
    img = clean_img((pics[0].get("fullsize") or pics[0].get("thumb") if pics else None)
                    or media.get("thumbnail") or ext.get("thumb"))
    return {"link": ext.get("uri"), "img": img}


def x_post(url):
    """An X post's picture and the page it links to, from the free FxTwitter mirror (X's own API is paid)."""
    m = TWEET_RE.search(url or "")
    if not m:
        return None
    try:
        r = HTTP.get(f"https://api.fxtwitter.com/{m.group(1)}/status/{m.group(2)}", timeout=15)
        tw = (r.json() or {}).get("tweet") if r.ok else None
    except (requests.RequestException, ValueError):
        return None
    if not tw:
        return None
    media = tw.get("media") or {}
    photos, videos = media.get("photos") or [], media.get("videos") or []
    img = clean_img((photos[0].get("url") if photos else None) or (videos[0].get("thumbnail_url") if videos else None))
    links = re.findall(r"https://[^\s<>\"]+", tw.get("text") or "")
    for ent in ((tw.get("raw_text") or {}).get("facets") or []):
        if isinstance(ent, dict) and str(ent.get("replacement") or "").startswith("https://"):
            links.append(ent["replacement"])
    link = next((l_ for l_ in links if not any(d in l_ for d in ("x.com/", "twitter.com/", "t.co/"))), None)
    vids = [v.get("url") for v in videos if str(v.get("url") or "").startswith("https://")][:2]
    return {"link": link, "img": img, "text": tw.get("text") or "", "videos": vids}


def model_key(name):
    """'Nano Banana 3', 'nano-banana-3' and 'Nano Banana v3' are the same model."""
    return re.sub(r"[^a-z0-9.]", "", plain(name)).strip(".")


VARIANT_RE = re.compile(r"(?:base|instruct|it|chat|dev|comfy|comfyui|fp8|bf16|gguf|mlx|awq|hf|diffusers|preview|release)+$")


def model_groups(items):
    """Model cards grouped by the model they are about. 'kling4.5preview' and 'inkling2minibase' join 'kling4.5'
    and 'inkling2mini'; a name without a version ('DeepSeek Flash') joins the one versioned name that holds all
    its words ('DeepSeek V4.1 Flash 1214')."""
    models = [i for i in items if i["c"] == "models" and model_key(i.get("mn"))]
    first = lambda n: MULTI_NAME_RE.split(n)[0] or n  # 'PixVerse V7 / Kling 4.5 Preview' is about PixVerse V7 first
    mkey = lambda i: model_key(first(i["mn"]))
    keys = sorted({mkey(i) for i in models}, key=len)
    root = {}
    for k in keys:
        root[k] = next((r for r in keys if len(r) >= 4 and r != k and k.startswith(r) and root.get(r) == r
                        and VARIANT_RE.fullmatch(k[len(r):])), k)
    words = {}
    for i in models:
        words.setdefault(mkey(i), set(re.findall(r"[a-z0-9.]+", plain(first(i["mn"])))))
    for k, w in words.items():
        if re.search(r"\d", k) or not w or (len(w) == 1 and len(k) < 6):
            continue
        # 'DeepSeek Flash' joins 'DeepSeek V4.1 Flash 1214'; 'Titanium' joins 'Gemini Titanium'
        homes = {root[o] for o, ow in words.items() if o != k and w < ow and (len(w) == 1 or re.search(r"\d", o))}
        if len(homes) == 1:
            root[k] = homes.pop()
    groups = {}
    for i in models:
        groups.setdefault(root[mkey(i)], []).append(i)
    return groups


MULTI_NAME_RE = re.compile(r"\s*(?:/|,|&|\band\b|\bvs\.?)\s*", re.I)


def merge_duplicates(items):
    """One card per model: stories about the same model (from different runs or sources) are folded into the
    best one, which keeps every video, picture and score and lists the others as 'Also covered by'."""
    groups = model_groups(items)
    weak = ("Google News", "Bluesky", "X via", "Hacker News", "LMArena", "Artificial Analysis")
    drop = set()
    for group in groups.values():
        if len(group) < 2:
            continue
        group.sort(key=lambda i: (bool(MULTI_NAME_RE.search(i["mn"])), not re.search(r"\d", i["mn"]),
                                  -len(i["mn"]) if not re.search(r"\d", i["mn"]) else 0, -i["imp"],
                                  any(w in i["src"] for w in weak), not i.get("bench"), i["d"]))
        best = group[0]
        more = best.setdefault("more", [])
        for o in group[1:]:
            for k in ("demos", "gal", "civ", "apps", "bench", "facts"):
                have = best.get(k) or []
                add = [x for x in (o.get(k) or []) if x not in have]
                if k in ("bench", "facts") and not re.search(r"\d", o["mn"]) and re.search(r"\d", best["mn"]):
                    continue  # scores found for a name without a version may be another version's
                if add and (k != "bench" or not have):
                    best[k] = (have + add)[:{"demos": 6, "gal": 10, "civ": 6, "apps": 3, "bench": 8, "facts": 4}[k]]
                    if k == "gal":
                        best[k] = tidy_gal(have + add)
                    if k == "bench":  # the scores keep saying where they came from
                        for f in ("bsrc", "bo", "bimg"):
                            if o.get(f) is not None:
                                best[f] = o[f]
                            else:
                                best.pop(f, None)
            for k in ("img", "yt", "fr", "mo", "lk", "tw"):
                if o.get(k) and not best.get(k):
                    best[k] = o[k]
            for ref in [{"src": o["src"], "u": o["u"]}] + (o.get("more") or []):
                if ref["u"] != best["u"] and ref not in more:
                    more.append(ref)
            best["imp"] = max(best["imp"], o["imp"])
            drop.add(o["id"])
        best["more"] = more[:6]
    return [i for i in items if i["id"] not in drop], len(drop)


def health(items, sources):
    """What is still missing on the site, so problems show up without anyone having to look for them."""
    models = [i for i in items if i["c"] == "models"]
    keys = model_groups(items)
    checks = [
        ("Releases without benchmarks or launch pictures",
         [i for i in models if i["imp"] >= 3 and not i.get("bench") and not any(g["t"] == "img" for g in i.get("gal", []))],
         "rtry", 4),
        ("Releases whose maker's page has benchmarks that were not captured as a picture",
         [i for i in models if i.get("cx")], "cs", 3),
        ("Releases whose scores are not from the maker's own page",
         [i for i in models if i.get("bench") and not i.get("bo")], "rtry", 4),
        ("Image, video, audio, robot and 3D releases without real output",
         [i for i in models if i.get("mo") in ("image", "video", "audio", "robotics", "3d")
          and not (i.get("demos") or i.get("civ") or i.get("yt") or any(g["t"] != "img" for g in i.get("gal", [])))],
         "dtry", 6),
        ("Model stories without a model name", [i for i in models if not i.get("mn")], "ntry", 3),
        ("Same model on more than one card", [g[1] for g in keys.values() if len(g) > 1], None, 0),
        ("Google News links not turned into the real article", [i for i in items if "news.google.com" in i["u"]], "gnt", 4),
        ("Stories with no picture or video",
         [i for i in items if not (i.get("img") or i.get("yt") or i.get("gal") or i.get("demos") or i.get("civ"))],
         "ptry", 2),
        ("Built with AI stories without notes", [i for i in items if i["c"] == "uses" and not (i.get("how") or i.get("sh"))],
         None, 0),
        ("Output videos that look like talk", [i for i in models if any(
            d.get("id") and TALK_RE.search(d.get("t", "")) for d in i.get("demos", []))], None, 0),
    ]
    out = []
    for name, rows, counter, tries in checks:
        gave_up = sum(1 for i in rows if counter and i.get(counter, 0) >= tries)
        out.append({"check": name, "n": len(rows), "gave_up": gave_up,
                    "ex": [i.get("mn") or i["t"][:70] for i in rows[:5]]})
    bad = sorted(k for k, v in sources.items() if str(v).startswith("failed"))
    out.append({"check": "Sources that failed", "n": len(bad), "gave_up": 0, "ex": bad[:8]})
    return {"at": NOW.isoformat(timespec="minutes"), "checks": out}


def x_links_by_post(cfg):
    """Re-read the newsletters that round up X posts: the outside link next to each post (for older stories)."""
    out = {}
    for f in [f for f in cfg.get("feeds", []) if f.get("x_links")]:
        r = get(f["url"], f["name"])
        for e in (feedparser.parse(r.content).entries[:8] if r is not None else []):
            body = (e.get("content") or [{}])[0].get("value") or e.get("summary") or ""
            for a in BeautifulSoup(body, "html.parser").find_all("a", href=True):
                m = TWEET_RE.search(a["href"])
                if m:
                    lk = box_link(a.find_parent(["li", "p", "blockquote"]) or a)
                    if lk:
                        out.setdefault(f"https://x.com/{m.group(1)}/status/{m.group(2)}", lk)
    return out


def repair_model(i):
    """Find a release's official pages (its links, the pages they point to, its Hugging Face card, and news
    coverage if those have no numbers), then fill in benchmark scores, key facts and launch pictures."""
    words = search_words(i["mn"])
    pages = []

    def add(info, url, news=False):
        """Keep one copy per address: the fuller one (a model card's raw text beats its web page)."""
        if not info:
            return
        info.update(url=url, news=news)
        same = next((p_ for p_ in pages if p_["url"].rstrip("/") == url.rstrip("/")), None)
        if same is None:
            pages.append(info)
        elif len(SCORE_RE.findall(info["text"])) + len(info["text"]) / 1e5 > len(SCORE_RE.findall(same["text"])) + len(same["text"]) / 1e5:
            info["links"] = info.get("links") or same.get("links", [])
            info["media"] = info.get("media") or same.get("media", [])
            pages[pages.index(same)] = info
    if "news.google.com" in i["u"] or not any(h in i["u"] for h in NO_PAGE):
        add(open_page(i), i["u"])
    if i.get("lk") and not any(h in i["lk"] for h in NO_PAGE):
        add(page_info(i["lk"], official(i["lk"], i)), i["lk"])
    for href in naming_links([l_ for p_ in pages for l_ in p_.get("links", [])], words, 2):
        if href not in [p_["url"] for p_ in pages]:
            add(page_info(href, official(href, i)), href)
    card = hf_model_card(i)
    if card:
        add(card, card["url"])
    if not any(official(p_["url"], i) for p_ in pages) and i.get("wtry", 0) < 2:
        # the story never links to the maker: search the web for the launch page
        i["wtry"] = i.get("wtry", 0) + 1
        found_ = web_search(f"{i['mn']} {i['t'][:60]}") + web_search(f'"{i["mn"]}" announcement')
        hits = list(dict.fromkeys(u for u in found_ if official(u, i) and not any(h in u for h in LINK_SKIP)
                                  and "arxiv.org" not in u))
        used = []
        for u in hits[:4]:
            info = page_info(u, True)
            if not info:
                log(f"  could not open {u}")
            elif names_model(info["text"][:30000], i["mn"]):  # the page must name the model
                add(info, u)
                used.append(u)
            if len(used) >= 2:
                break
        log(f"  web search for {i['mn']}: {len(found_)} results; maker pages that name it: {used}")
    if not i.get("bench") and i["imp"] >= 3 and not any(has_scores(p_["text"]) for p_ in pages):
        for p_ in news_pages(i["mn"]):
            add(p_, p_["url"], news=True)
    found = ""
    scored = [p_ for p_ in pages if has_scores(p_["text"])]
    for p_ in scored:
        p_["off"] = official(p_["url"], i) and not p_["news"]
    scored.sort(key=lambda p_: (not p_["off"], -len(SCORE_RE.findall(p_["text"]))))
    log(f"  pages for {i['mn']}: " + "; ".join(f"{urlsplit(p_['url']).netloc} {len(p_['text'])} chars "
                                              f"{len(SCORE_RE.findall(p_['text']))} score words" for p_ in pages))
    have_official = i.get("bench") and i.get("bo")
    if scored and not have_official and (not i.get("bench") or scored[0]["off"]):
        use = [p_ for p_ in scored if p_["off"]][:2] or scored[:2]
        bench, facts = benchmarks(score_excerpt(use, i["mn"]))
        if bench:
            i["bench"], i["bsrc"], i["bo"] = bench, use[0]["url"], int(bool(use[0]["off"]))
            found += f" {len(bench)} benchmarks from {urlsplit(use[0]['url']).netloc}"
        if facts and (not i.get("facts") or use[0]["off"]):
            i["facts"] = facts
    if not i.get("bo"):
        # no scores from the maker's text: they may only be in a picture (Qwen and Gemini put their tables in images)
        pics = [m["u"] for p_ in pages if official(p_["url"], i) and not p_["news"] for m in p_.get("media", [])
                if m["t"] == "img" and not BADGE_RE.search(m["u"])]
        pics += [m["u"] for m in i.get("gal", []) if m["t"] == "img" and not BADGE_RE.search(m["u"])]
        if pics and i.get("ctry2", 0) < 2:
            i["ctry2"] = i.get("ctry2", 0) + 1
            charts = {m["u"] for m in [m for p_ in pages for m in p_.get("media", [])] + (i.get("gal") or []) if m.get("c")}
            bench, pic = chart_scores(i["mn"], pics, charts)
            if bench:
                i.update(bench=bench, bo=1)
                i.pop("bimg", None)
                if pic:
                    i.update(bsrc=pic, bimg=1)
                else:
                    i["bsrc"] = next((p_["url"] for p_ in pages if official(p_["url"], i)), i["u"])
                found += f" {len(bench)} benchmarks read from a launch chart"
            else:
                found += f" (looked at {min(3, len(pics))} launch pictures: no readable scores)"
    before = list(i.get("gal") or [])
    gal = list(before)  # a copy: adding to the card's own list made the count check always equal (and skipped the cap)
    for p_ in pages:
        if not p_["news"]:
            gal += [m for m in p_.get("media", []) if m not in gal and m["u"] not in (i.get("yt"), i.get("img"))
                    and (m["t"] != "img" or official(p_["url"], i))]
    gal = tidy_gal(gal)
    new_ = [m for m in gal if m not in before]
    if new_ or len(gal) != len(before):
        if new_:
            found += f" {len(new_)} launch pictures or videos"
        i["gal"] = gal
    pic = next((p_["img"] for p_ in pages if p_.get("img")), None)
    if pic and not i.get("img") and not i.get("yt"):
        i["img"] = pic
    log(f"  release details for {i['mn']}: read {len(pages)} pages "
        f"({', '.join(urlsplit(p_['url']).netloc for p_ in pages)}); found{found or ' nothing new'}")


REPAIR_VERSION = 7  # raise this after improving the release search, so releases that ran out of tries get new ones


def repair(items, cfg):
    """Go over every recent story, new and old, and fill in what is missing. Each fix has a try counter on the
    story, so gaps are retried on later runs (and given up on only after several tries)."""
    if time.monotonic() - START > TIME_BUDGET + 600:
        log("Repair pass skipped: out of time")
        return items
    def safe(fn):
        def run(i):
            try:
                fn(i)
            except Exception as e:  # one story must never stop the run
                log(f"  repair failed for {i['t'][:50]}: {type(e).__name__}: {e}")
        return run

    tidied = 0
    for i in items:
        hf = re.match(r"https://huggingface\.co/(?!spaces/|papers/|blog/|datasets/)([\w.-]+/[\w.-]+)", i.get("bsrc") or "")
        if hf and i.get("mn") and other_version(i["mn"], hf.group(1)) and hf.group(1) not in i["u"]:
            log(f"  {i['mn']}: scores were from {hf.group(1)}, another version's page; looking again")
            for k in ("bench", "bsrc", "bo", "bimg", "facts", "rtry", "ctry2"):
                i.pop(k, None)
        if i.get("apps"):  # 'Try it' links never point at uncensored or adult copies
            i["apps"] = [a for a in i["apps"] if not UNSAFE_APP_RE.search(a.get("u", ""))]
        if i.get("gal"):
            g = tidy_gal(i["gal"])
            if g != i["gal"]:
                tidied += len(i["gal"]) - len(g)
                i["gal"] = g
            if not g:
                i.pop("gal")
    if tidied:
        log(f"Removed {tidied} junk or extra launch pictures")

    # 1. third parties' fine-tunes of another lab's model are not releases
    hf_cards = [i for i in items if i["c"] == "models" and i.get("src") == "Hugging Face" and "ftc" not in i
                and re.match(r"https://huggingface\.co/[\w.-]+/[\w.-]+$", i["u"])][:20]
    copies = set()

    def base_check(i):
        b = hf_model_base(i["u"].split("huggingface.co/")[1])
        if b is not None:
            i["ftc"] = 1
        if b:
            copies.add(i["id"])
            log(f"  {i['mn'] or i['t'][:40]} is a fine-tune of {b}: removed from releases")
    with ThreadPoolExecutor(8) as ex:
        list(ex.map(safe(base_check), hf_cards))
    items = [i for i in items if i["id"] not in copies]

    # 2. one card per model
    items, merged = merge_duplicates(items)
    if merged:
        log(f"Merged {merged} repeat stories into the card for the same model")

    # 3. Google News links become the real article
    gn = [i for i in items if "news.google.com" in i["u"] and i.get("gnt", 0) < 4][:40]

    def decode(i):
        real = decode_google_news(i["u"])
        if real:
            i["u"] = real
            i.pop("gnt", None)
        else:
            i["gnt"] = i.get("gnt", 0) + 1
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(safe(decode), gn))

    # 4. the outside page that a Bluesky or X post points to
    xs = [i for i in items if not i.get("lk") and i["src"].startswith("X via") and "xl" not in i]
    if xs:
        by_post = x_links_by_post(cfg)
        for i in xs:
            i["xl"] = 1
            if by_post.get(i.get("tw") or i["u"]):
                i["lk"] = by_post[i.get("tw") or i["u"]]
    xp = [i for i in items if TWEET_RE.search(i.get("tw") or i["u"]) and i.get("xtry", 0) < 2
          and (not i.get("img") or (i["c"] in ("models", "robotics") and "xv" not in i))][:40]

    def x_fix(i):
        i["xtry"] = i.get("xtry", 0) + 1
        got = x_post(i.get("tw") or i["u"])
        if got and i["c"] in ("models", "robotics"):
            i["xv"] = 1
            gal = i.get("gal") or []
            add = [{"t": "video", "u": v} for v in got["videos"] if {"t": "video", "u": v} not in gal]
            if add:
                i["gal"] = tidy_gal(add + gal)  # the maker's own demo video
        if got and TWEET_RE.search(i["u"]):
            if got["link"] and not i.get("lk"):
                i["lk"] = got["link"]
            if got["img"] and not i.get("img") and not i.get("yt"):
                i["img"] = got["img"]
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(safe(x_fix), xp))
    if xp:
        log(f"  X posts read through FxTwitter: {sum(1 for i in xp if i.get('img'))} of {len(xp)} have a picture, "
            f"{sum(1 for i in xp if i.get('lk'))} link to a page")
    bs = [i for i in items if "bsky.app" in i["u"] and i.get("btry", 0) < 2
          and (not i.get("img") or (i["c"] == "models" and not i.get("lk")))][:40]

    def bsky_fix(i):
        i["btry"] = i.get("btry", 0) + 1
        got = bsky_post(i["u"])
        if got:
            if got["link"] and not i.get("lk"):
                i["lk"] = got["link"]
            if got["img"] and not i.get("img") and not i.get("yt"):
                i["img"] = got["img"]
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(safe(bsky_fix), bs))

    for i in items:  # when the search gets better, every release gets a fresh round of tries
        if i["c"] == "models" and i.get("rv", 0) < REPAIR_VERSION:
            i["rv"] = REPAIR_VERSION
            for k in ("rtry", "ctry2", "dtry", "gtry", "ctry", "xtry", "wtry"):
                i.pop(k, None)
        if i.get("mn") and re.search(r"[^\x00-\x7f]", i["mn"]) and "tl" not in i:
            i["tl"] = 1
            for k in ("dtry", "gtry", "rtry", "ctry"):
                i.pop(k, None)

    # 5a. the makers' own benchmark charts, for every release (scores found in the text do not replace the picture)
    for i in items:
        if i["c"] == "models" and generic_name(i.get("mn")) and (i.get("bench") or i.get("gal")):
            for k in ("bench", "bsrc", "bo", "bimg", "facts", "gal"):  # they belong to some other model
                i.pop(k, None)
    has_chart = lambda i: any(m.get("c") for m in i.get("gal") or [])  # noqa: E731
    look = [i for i in items if i["c"] == "models" and i.get("mn") and not generic_name(i["mn"])
            and i.get("ct", 0) < (1 if has_chart(i) else 3)]
    look.sort(key=lambda i: (i.get("ct", 0), -i["imp"]))
    look = look[:40]

    def find_charts(i):
        i["ct"] = i.get("ct", 0) + 1
        own, urls = release_pages(i)
        got = []
        for u in urls:
            info = page_info(u, True)
            if info and (u in own or names_model(info["text"][:30000], i["mn"])):
                got += [m for m in info["media"] if m.get("c")]
        if got:
            i["gal"] = tidy_gal((i.get("gal") or []) + got)
        if i.get("bimg") and has_chart(i) and not any(m.get("c") and m["u"] == i.get("bsrc") for m in i["gal"]):
            for k in ("bo", "bimg", "bsrc", "ctry2", "rtry"):  # read from the wrong picture: read the chart again
                i.pop(k, None)
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(safe(find_charts), look))
    if look:
        log(f"  benchmark charts: looked at {len(look)} releases, {sum(1 for i in look if has_chart(i))} have one ({elapsed()})")

    # 5. releases: benchmarks, key facts and launch pictures from official pages
    need = [i for i in items if i["c"] == "models" and i.get("mn") and not generic_name(i["mn"]) and i.get("rtry", 0) < 4
            and (not i.get("bench") or not i.get("bo") or not any(g["t"] == "img" for g in i.get("gal", [])))]
    for i in items:  # scores saved before their source was recorded get one more look for the maker's own page
        if i.get("bench") and "bsrc" not in i and i.get("rtry", 0) >= 4 and "oldb" not in i:
            i["oldb"], i["rtry"] = 1, 3
            need.append(i)
    need.sort(key=lambda i: (-i["imp"], i.get("rtry", 0)))
    need = need[:30]

    def fix_release(i):
        i["rtry"] = i.get("rtry", 0) + 1
        repair_model(i)
    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(safe(fix_release), need))

    # 6. a picture for stories with none
    bare = [i for i in items if not (i.get("img") or i.get("yt") or i.get("gal") or i.get("demos") or i.get("civ"))
            and i.get("ptry", 0) < 2][:40]

    def picture(i):
        i["ptry"] = i.get("ptry", 0) + 1
        for u in (i.get("lk"), i["u"]):
            if not u or any(h in u for h in NO_PAGE):
                continue
            info = page_info(u)
            if info and info["yt"] and i["c"] not in ("models", "uses"):
                i["yt"] = info["yt"]
                return
            pic = info and (info["img"] or next((m["u"] for m in info["media"] if m["t"] == "img"), None))
            if pic:
                i["img"] = pic
                return
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(safe(picture), bare))
    log(f"Repair pass: {len(gn)} Google News links, {len(xs) + len(bs) + len(xp)} post links, {len(need)} releases, "
        f"{len(bare)} stories without a picture ({elapsed()})")
    if BROWSER["opened"]:
        log(f"Opened {BROWSER['opened']} JavaScript-only maker pages in the browser, {BROWSER['worked']} worked")
    return items


# ---------------------------------------------------------------- Reddit posts, fetched live + found elsewhere
# Reddit turns away the job's servers, and its API no longer takes new apps. So the job gets the live top posts
# through other routes: rss2json's mirror of Reddit's own top RSS (live titles, upvotes, comments and media),
# with Reddit's public top.json and the Arctic Shift archive as fallbacks. Arctic Shift also fills in links,
# flairs, galleries and fallback video URLs. It still finds the same posts via the AINews newsletter's "AI Reddit
# Recap" (for summaries and comment roundups), Bluesky and Hacker News. It writes docs/reddit_found.json. The
# reader's browser also loads the live top posts straight from Reddit when it can, and merges them by id.

REDDIT_RSS2JSON = "https://api.rss2json.com/v1/api.json"
REDDIT_ARCTIC = "https://arctic-shift.photon-reddit.com/api/posts"
REDDIT_BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                     "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
REDDIT_CFG = ROOT / "docs" / "reddit.json"
REDDIT_FOUND = Path(os.environ.get("REDDIT_FOUND_PATH", ROOT / "docs" / "reddit_found.json"))
REDDIT_POST_RE = re.compile(r"https?://(?:www\.|old\.|new\.|np\.)?reddit\.com/r/(\w+)/comments/([a-z0-9]{4,12})"
                            r"(?:/([\w%-]*))?", re.I)
REDDIT_ID_RE = re.compile(r"[a-z0-9]{4,12}")
REDDIT_PIC_RE = re.compile(r"^https://(?:i\.redd\.it|preview\.redd\.it|i\.imgur\.com)/\S+", re.I)
ACTIVITY_RE = re.compile(r"\((?:Activity|Score)\s*:\s*([\d,]+)", re.I)
REDDIT_OG_RE = re.compile(r"^(?:From the \w+ community on Reddit|r/\w+ on Reddit|Reddit - [^:]+)\s*:\s*", re.I)


def slug_title(slug):
    """A post's title from the words in its link, for when nothing else says it (Reddit cuts long ones short)."""
    words = re.sub(r"[_-]+", " ", slug or "").strip()
    return (words[:1].upper() + words[1:] + ("…" if len(words) >= 45 else "")) if words else ""


def reddit_post(sub, pid, title, when, via, **kw):
    return {"id": pid.lower(), "sub": sub, "t": re.sub(r"\s+", " ", title).strip()[:300],
            "u": f"https://www.reddit.com/r/{sub}/comments/{pid.lower()}/", "at": when.isoformat(timespec="minutes"),
            "via": [via], **{k: v for k, v in kw.items() if v}}


def ainews_reddit(html, when, issue_url):
    """The posts in one AINews issue's Reddit recap. Each is a list item that starts with the post's title in bold
    (linked to the post) and '(Activity: N)', then a summary, then a list of what commenters said."""
    import copy
    soup = BeautifulSoup(html, "html.parser")
    out = []
    for a in soup.find_all("a", href=True):
        m = REDDIT_POST_RE.match(a["href"])
        bold = a.find_parent(["strong", "b"]) or a.find(["strong", "b"])  # **[title](link)** comes out either way
        box = (a.find_parent("li") or a.find_parent("p")) if m and bold else None
        if not box:
            continue
        lead = copy.copy(box)
        for x in lead.find_all(["ul", "ol"]):
            x.decompose()  # the nested list is what commenters said
        text = re.sub(r"\s+", " ", lead.get_text()).strip()  # the page's own spaces, so none lands before a comma
        act = ACTIVITY_RE.search(text)
        if not act:
            continue  # a passing link, not a recap entry
        summary = text[act.end():].lstrip(" ):").strip()
        notes = []
        for ul in box.find_all(["ul", "ol"], recursive=False) + [u for p in box.find_all("p", recursive=False)
                                                                  for u in p.find_all(["ul", "ol"], recursive=False)]:
            for li in ul.find_all("li", recursive=False):
                t = re.sub(r"\s+", " ", li.get_text()).strip()
                if len(t) > 40:
                    notes.append(t[:500])
        links = [x.get("href") or x.get("src") or "" for x in lead.find_all(["a", "img"])]
        pics = [u.replace("&amp;", "&") for u in links if REDDIT_PIC_RE.match(u)]
        yt = next((y.group(1) for y in map(YT_RE.search, links) if y), "")
        out.append(reddit_post(m.group(1), m.group(2), a.get_text().strip() or slug_title(m.group(3)), when,
                               {"n": "AINews", "u": issue_url}, score=int(act.group(1).replace(",", "")),
                               sc="activity", text=summary[:1500], notes=notes[:3], img=pics[0] if pics else "",
                               yt=yt, v=1 if any("v.redd.it/" in u for u in links) else 0))
    return out


def reddit_from_recaps(rcfg, since):
    out = []
    for url in rcfg.get("recaps", ["https://www.latent.space/feed"]):
        name = f"Reddit recap ({urlsplit(url).netloc})"
        r = get(url, name) or (time.sleep(5) or get(url, name))  # one more try after a dropped connection
        if r is None:
            continue
        n = 0
        for e in feedparser.parse(r.content).entries:
            t = e.get("published_parsed") or e.get("updated_parsed")
            d = datetime(*t[:6], tzinfo=UTC) if t else None
            body = (e.get("content") or [{}])[0].get("value") or e.get("summary") or ""
            links = len(REDDIT_POST_RE.findall(body))
            if not d or d < since or links < 3:
                continue
            got = ainews_reddit(body, d, e.get("link") or url)
            n += len(got)
            out += got
            if not got:  # links but no recap entries read: show how the page writes them, to fix the reader
                i = REDDIT_POST_RE.search(body).start()
                log(f"  {name}: '{e.get('title', '')[:60]}' has {links} Reddit links but no recap entries read; "
                    f"around the first: {body[max(0, i - 300):i + 400]!r}")
        status[name] = f"ok: {n} posts" if n else "ok: no Reddit recap this week"
    return out


def reddit_from_bluesky(subs, since):
    """Bluesky posts from the past week that link to a post in one of the subreddits."""
    name = "Reddit links on Bluesky"
    tok = bsky_token()
    if not tok:
        status[name] = "skipped: needs the BLUESKY_HANDLE and BLUESKY_APP_PASSWORD secrets"
        return []
    out = []
    for sub in subs:
        params = {"q": sub, "domain": "reddit.com", "sort": "top", "limit": 50,
                  "since": since.strftime("%Y-%m-%dT%H:%M:%SZ")}
        try:
            r = HTTP.get("https://bsky.social/xrpc/app.bsky.feed.searchPosts", timeout=20, params=params,
                         headers={"Authorization": f"Bearer {tok}"})
            if r.status_code == 400:  # no link filter on this server: search for the subreddit's address instead
                params.pop("domain")
                params["q"] = f"reddit.com/r/{sub}"
                r = HTTP.get("https://bsky.social/xrpc/app.bsky.feed.searchPosts", timeout=20, params=params,
                             headers={"Authorization": f"Bearer {tok}"})
            if not r.ok:
                status[name] = f"failed: HTTP {r.status_code}"
                continue
            posts = r.json().get("posts", [])
        except (requests.RequestException, ValueError):
            continue
        for post in posts:
            embed = post.get("embed") or {}
            ext = embed.get("external") or (embed.get("media") or {}).get("external") or {}
            rec = post.get("record") or {}
            found = {(m.group(1), m.group(2).lower()): m.group(3) for m in REDDIT_POST_RE.finditer(json.dumps(post))
                     if m.group(1).lower() == sub.lower()}
            for (s, pid), slug in list(found.items())[:1]:
                own = bool(REDDIT_POST_RE.match(ext.get("uri", "")))
                title = REDDIT_OG_RE.sub("", ext.get("title", "")) if own else ""
                desc = ext.get("description", "") if own else ""
                if re.match(r"(?i)explore this post|^$", desc):
                    desc = ""
                handle = (post.get("author") or {}).get("handle", "")
                said = (rec.get("text") or "").strip()
                out.append(reddit_post(s, pid, title or slug_title(slug) or said[:120], parse_time(rec.get("createdAt")) or NOW,
                                       {"n": "Bluesky", "u": f"https://bsky.app/profile/{handle}/post/"
                                                            f"{post.get('uri', '').rsplit('/', 1)[-1]}",
                                        "who": f"@{handle}", "said": said[:300], "likes": post.get("likeCount", 0)},
                                       text=desc[:600], img=clean_img(ext.get("thumb")) if own else ""))
    status.setdefault(name, f"ok: {len(out)} posts")
    return out


def reddit_from_hn(subs, since):
    """Hacker News stories from the past week that are links to Reddit posts about AI."""
    name = "Reddit links on Hacker News"
    r = get("https://hn.algolia.com/api/v1/search_by_date", name, params={
        "query": "reddit.com", "restrictSearchableAttributes": "url", "tags": "story", "hitsPerPage": 200,
        "numericFilters": f"created_at_i>{int(since.timestamp())},points>=10"})
    if r is None:
        return []
    out, mine = [], {s.lower() for s in subs}
    for h in r.json().get("hits", []):
        m = REDDIT_POST_RE.match(h.get("url") or "")
        title = h.get("title") or ""
        if not m or (m.group(1).lower() not in mine and not AI_RE.search(title)):
            continue
        out.append(reddit_post(m.group(1), m.group(2), title, parse_time(h.get("created_at")) or NOW,
                               {"n": "Hacker News", "u": f"https://news.ycombinator.com/item?id={h.get('objectID')}",
                                "points": h.get("points", 0), "nc": h.get("num_comments", 0)}))
    status[name] = f"ok: {len(out)} posts"
    return out


def reddit_live_time(s):
    """A time from rss2json's pubDate ('2026-12-15 20:09:14', UTC), or None."""
    s = str(s or "").strip()
    if not s:
        return None
    return parse_time(s if ("T" in s or "+" in s or s.endswith("Z")) else s.replace(" ", "T") + "Z")


def reddit_preview_img(d):
    """The largest preview image in a Reddit post's data, or its thumbnail."""
    pv = d.get("preview") if isinstance(d, dict) else None
    if isinstance(pv, dict):
        imgs = pv.get("images") or []
        if imgs and isinstance(imgs[0], dict):
            im = imgs[0]
            best = ""
            for res in im.get("resolutions") or []:
                if isinstance(res, dict) and (res.get("width") or 0) >= 640 and res.get("url"):
                    best = res["url"]
            src = (im.get("source") or {}).get("url") if isinstance(im.get("source"), dict) else ""
            u = str(best or src or "").replace("&amp;", "&")
            if u.startswith("https://"):
                return u
    th = str(d.get("thumbnail") or "")
    return th if th.startswith("https://") else ""


def reddit_gallery_urls(d):
    """The gallery pictures of a Reddit post, in order."""
    mm = d.get("media_metadata")
    if not isinstance(mm, dict):
        return []
    order = []
    gd = d.get("gallery_data")
    if isinstance(gd, dict):
        order = [str(it.get("media_id") or "") for it in (gd.get("items") or []) if isinstance(it, dict)]
    if not order:
        order = list(mm.keys())
    out = []
    for mid in order:
        m = mm.get(mid) or {}
        if not isinstance(m, dict):
            continue
        s = m.get("s") if isinstance(m.get("s"), dict) else {}
        u = str(s.get("u") or s.get("gif") or m.get("u") or "").replace("&amp;", "&")
        if u.startswith("https://") and u not in out:
            out.append(u)
        if len(out) >= 10:
            break
    return out


def reddit_external_link(d):
    """(url, domain) for a link post that points away from Reddit."""
    if not isinstance(d, dict) or d.get("is_self"):
        return "", ""
    url = str(d.get("url") or d.get("url_overridden_by_dest") or "")
    if not url.startswith("https://"):
        return "", ""
    host = urlsplit(url).netloc.lower().removeprefix("www.")
    if not host or any(host == x or host.endswith("." + x) for x in ("reddit.com", "redd.it")):
        return "", ""
    return url, str(d.get("domain") or host)


def reddit_video_urls(d):
    """{hls, mp4} from a Reddit post's media data, when it has a hosted video."""
    rv = None
    for k in ("secure_media", "media"):
        sm = d.get(k) if isinstance(d, dict) else None
        if isinstance(sm, dict) and isinstance(sm.get("reddit_video"), dict):
            rv = sm["reddit_video"]
            break
    if not rv and isinstance(d, dict) and isinstance(d.get("preview"), dict):
        pv = d["preview"].get("reddit_video_preview")
        if isinstance(pv, dict):
            rv = pv
    if not rv:
        return None
    out = {}
    hls = str(rv.get("hls_url") or "")
    mp4 = str(rv.get("fallback_url") or rv.get("scrubber_media_url") or "")
    if hls.startswith("https://"):
        out["hls"] = hls
    if mp4.startswith("https://"):
        out["mp4"] = mp4
    return out or None


def reddit_post_from_data(d, sub, via, since=None, min_score=0):
    """A found post from a full Reddit-style post object (Reddit's JSON or Arctic Shift)."""
    if not isinstance(d, dict) or d.get("over_18") or d.get("removed_by_category") or d.get("stickied"):
        return None
    pid = str(d.get("id") or "").lower()
    title = re.sub(r"\s+", " ", str(d.get("title") or "")).strip()
    if not REDDIT_ID_RE.fullmatch(pid) or not title:
        return None
    try:
        when = datetime.fromtimestamp(int(d.get("created_utc") or 0), UTC)
    except (TypeError, ValueError, OSError):
        return None
    if since and when < since:
        return None
    score = int(d.get("score") or 0)
    if score < min_score:
        return None
    nc = int(d.get("num_comments") or 0)
    gal = reddit_gallery_urls(d)
    img = reddit_preview_img(d) or (gal[0] if gal else "")
    text = str(d.get("selftext") or "").strip()
    if text in ("[removed]", "[deleted]"):
        text = ""
    text = text[:1500]
    link, dom = reddit_external_link(d)
    yt = ""
    if link:
        ym = YT_RE.search(link) or re.search(r"(?:youtube\.com/(?:watch\?v=|embed/|shorts/|live/)|youtu\.be/)([\w-]{11})", link)
        if ym:
            yt = ym.group(1)
    vid = reddit_video_urls(d)
    v = 1 if (vid or d.get("is_video") or d.get("post_hint") in ("hosted:video", "rich:video")
              or str(d.get("url") or "").startswith("https://v.redd.it/")) else 0
    p = reddit_post(sub, pid, title, when, via, score=score, nc=nc, au=str(d.get("author") or ""),
                    text=text, img=img, gal=gal, vid=vid, link=link, dom=dom,
                    flair=str(d.get("link_flair_text") or ""), yt=yt, v=v, live=1)
    if v and not vid:
        vm = re.search(r"(?:v\.redd\.it/|packaged-media\.redd\.it/)([a-z0-9]+)", str(d.get("url") or ""))
        if vm:
            p["_vvid"] = vm.group(1)
    return p


def reddit_video_info(vid):
    """Stable HLS master and best direct CMAF mp4 for a Reddit-hosted video, or None."""
    if not re.fullmatch(r"[a-z0-9]{4,20}", vid or ""):
        return None
    try:
        r = HTTP.get(f"https://v.redd.it/{vid}/HLSPlaylist.m3u8", timeout=15)
    except requests.RequestException:
        return None
    if not r.ok:
        return None
    pairs = re.findall(r"RESOLUTION=\d+x(\d+)[^\n]*\n(?:#[^\n]*\n)*?([^\s]+\.m3u8)", r.text)
    heights = [int(m.group(1)) for _, name in pairs if (m := re.fullmatch(r"CMAF_(\d+)\.m3u8", name.strip()))]
    if not heights:
        heights = [int(x) for x in re.findall(r"\bCMAF_(\d+)\.m3u8\b", r.text)]
    if not heights:
        return None
    return {"hls": f"https://v.redd.it/{vid}/HLSPlaylist.m3u8",
            "mp4": f"https://v.redd.it/{vid}/CMAF_{max(heights)}.mp4"}


def reddit_posts_from_rss2json(sub, items, since, min_score, via):
    """Live top posts parsed from rss2json's copy of Reddit's top RSS feed."""
    out = []
    for it in items:
        if not isinstance(it, dict):
            continue
        link = str(it.get("link") or "")
        guid = str(it.get("guid") or "")
        pid = guid[3:] if guid.startswith("t3_") else ""
        if not pid:
            m = re.search(r"/comments/([a-z0-9]{4,12})", link)
            pid = m.group(1) if m else ""
        pid = pid.lower()
        if not REDDIT_ID_RE.fullmatch(pid):
            continue
        title = re.sub(r"\s+", " ", str(it.get("title") or "")).strip()
        when = reddit_live_time(it.get("pubDate"))
        if not title or not when or when < since:
            continue
        stats = it.get("stats") if isinstance(it.get("stats"), dict) else {}
        try:
            score = int(stats.get("likes") or 0)
        except (TypeError, ValueError):
            score = 0
        try:
            nc = int(stats.get("comments") or 0)
        except (TypeError, ValueError):
            nc = 0
        if score < min_score:
            continue
        enc = it.get("enclosure")
        if isinstance(enc, list):
            enc = enc[0] if enc and isinstance(enc[0], dict) else {}
        if not isinstance(enc, dict):
            enc = {}
        thumb = str(it.get("thumbnail") or enc.get("thumbnail") or "")
        if not thumb.startswith("https://"):
            thumb = ""
        soup = BeautifulSoup(str(it.get("content") or ""), "html.parser")
        video = soup.find("video")
        imgs = []
        for im in soup.find_all("img"):
            src = str(im.get("src") or "")
            if src.startswith("https://") and src not in imgs:
                imgs.append(src)
        vid = None
        v = 0
        vvid = ""
        img = ""
        gal = []
        if video:
            v = 1
            poster = str(video.get("poster") or "")
            src_tag = video.find("source")
            src_url = str(src_tag.get("src") or "") if src_tag else str(video.get("src") or "")
            vm = re.search(r"(?:packaged-media|v)\.redd\.it/([a-z0-9]+)",
                           " ".join([src_url, str(enc.get("link") or ""), link]))
            vvid = vm.group(1) if vm else ""
            img = poster if poster.startswith("https://") else ""
        elif imgs:
            img = imgs[0]
            if len(imgs) > 1:
                gal = imgs[:10]
        md = soup.find("div", class_="md")
        text = text_of(str(md), 1500) if md else ""
        au = re.sub(r"^/?u/", "", str(it.get("author") or "")).strip()
        p = reddit_post(sub, pid, title, when, via, score=score, nc=nc, au=au, text=text, img=img,
                        gal=gal, v=v, live=1)
        if vvid:
            p["_vvid"] = vvid
        if thumb and not p.get("img"):
            p["_thumb"] = thumb
        out.append(p)
    return out


def reddit_direct_json(sub, time_range):
    """Reddit's own top.json (works only where Reddit lets the runner through)."""
    try:
        r = HTTP.get(f"https://www.reddit.com/r/{sub}/top.json", params={
            "t": time_range, "limit": 100, "raw_json": 1}, timeout=15,
            headers={"User-Agent": REDDIT_BROWSER_UA, "Accept": "application/json"})
        if not r.ok:
            return None, f"HTTP {r.status_code}"
        data = r.json().get("data") or {}
        children = data.get("children") if isinstance(data, dict) else None
        if not isinstance(children, list):
            return None, "no posts"
        return [c["data"] for c in children if isinstance(c, dict) and isinstance(c.get("data"), dict)], ""
    except (requests.RequestException, ValueError) as e:
        return None, type(e).__name__


def reddit_arctic_ids(ids):
    """Post details from the Arctic Shift archive, by id, in batches of 50."""
    out = {}
    ids = [i for i in dict.fromkeys(ids) if i]
    for n in range(0, len(ids), 50):
        batch = ids[n:n + 50]
        for attempt in range(2):
            try:
                r = HTTP.get(f"{REDDIT_ARCTIC}/ids", params={"ids": ",".join(batch)}, timeout=30)
                if not r.ok:
                    if attempt == 0:
                        time.sleep(1)
                    continue
                for p in r.json().get("data") or []:
                    if isinstance(p, dict) and p.get("id"):
                        out[str(p["id"]).lower()] = p
                break
            except (requests.RequestException, ValueError):
                if attempt == 0:
                    time.sleep(1)
    return out


def reddit_arctic_search(sub, days, since, min_score, via):
    """Fallback: recent posts from Arctic Shift's search API, filtered by score locally.
    (Arctic Shift delays scores by about a day, so this is only used when the live mirrors fail.)"""
    rows = []
    before = None
    for _ in range(3):  # up to ~300 recent posts
        params = {"subreddit": sub, "after": f"{days}d", "sort": "desc", "limit": 100}
        if before:
            params["before"] = int(before)
        try:
            r = HTTP.get(f"{REDDIT_ARCTIC}/search", params=params, timeout=25)
            if not r.ok:
                break
            data = r.json().get("data") or []
        except (requests.RequestException, ValueError):
            break
        if not isinstance(data, list) or not data:
            break
        rows += [p for p in data if isinstance(p, dict)]
        times = [int(p.get("created_utc") or 0) for p in data if isinstance(p, dict) and p.get("created_utc")]
        if not times:
            break
        oldest = min(times)
        if before == oldest or oldest <= int(since.timestamp()) or len(data) < 100:
            break
        before = oldest
    out = []
    for d in rows:
        p = reddit_post_from_data(d, sub, via, since=since, min_score=min_score)
        if p:
            out.append(p)
    by = {}
    for p in out:
        if p["id"] not in by or (p.get("score") or 0) > (by[p["id"]].get("score") or 0):
            by[p["id"]] = p
    return sorted(by.values(), key=lambda p: (-(p.get("score") or 0), p["at"]))[:100]


def reddit_apply_details(p, d):
    """Fill details from Arctic Shift / Reddit data into a post parsed from rss2json (keeping its live score)."""
    if not isinstance(p, dict) or not isinstance(d, dict):
        return
    if d.get("over_18") or d.get("removed_by_category") or d.get("stickied"):
        p["_drop"] = 1
    if not p.get("au") and d.get("author"):
        au = str(d.get("author") or "").strip()
        if au and au not in ("[deleted]", "AutoModerator"):
            p["au"] = au
    if not p.get("flair") and d.get("link_flair_text"):
        p["flair"] = str(d.get("link_flair_text")).strip()[:60]
    if "nc" not in p and d.get("num_comments") is not None:
        p["nc"] = int(d.get("num_comments") or 0)
    if not p.get("score") and d.get("score"):
        p["score"] = int(d.get("score") or 0)
    link, dom = reddit_external_link(d)
    if link and not p.get("link"):
        p["link"], p["dom"] = link, dom
    if not p.get("img"):
        im = reddit_preview_img(d)
        if im:
            p["img"] = im
    if not p.get("gal"):
        gal = reddit_gallery_urls(d)
        if gal:
            p["gal"] = gal
            if not p.get("img"):
                p["img"] = gal[0]
    if p.get("link") and not p.get("yt"):
        ym = (YT_RE.search(str(p["link"]))
              or re.search(r"(?:youtube\.com/(?:watch\?v=|embed/|shorts/|live/)|youtu\.be/)([\w-]{11})", str(p["link"])))
        if ym:
            p["yt"] = ym.group(1)
    if not p.get("vid"):
        vid = reddit_video_urls(d)
        if vid:
            p["vid"] = vid
            p["v"] = 1
        elif not p.get("_vvid"):
            vm = re.search(r"(?:v\.redd\.it/|packaged-media\.redd\.it/)([a-z0-9]+)", str(d.get("url") or ""))
            if vm:
                p["_vvid"] = vm.group(1)
                p["v"] = 1


def reddit_live(rcfg, since):
    """Fetch the configured subreddits' live top posts, with fallbacks, and enrich their details."""
    time_range = rcfg.get("time", "week")
    days = {"day": 1, "week": 7, "month": 30}.get(time_range, 7)
    out = []
    for s in rcfg.get("subs", []):
        sub = str(s.get("name") or "").strip()
        if not sub:
            continue
        min_score = int(s.get("min") or 0)
        via = {"n": "Reddit live", "u": f"https://www.reddit.com/r/{sub}/top/?t={time_range}"}
        name = f"Reddit live r/{sub} (rss2json)"
        items, err = None, ""
        try:
            r = HTTP.get(REDDIT_RSS2JSON, params={
                "rss_url": f"https://www.reddit.com/r/{sub}/top/.rss?t={time_range}&limit=100",
                "count": 100}, timeout=30)
            if not r.ok:
                err = f"HTTP {r.status_code}"
            else:
                j = r.json()
                if j.get("status") == "ok" and isinstance(j.get("items"), list):
                    items = j["items"]
                else:
                    err = f"error: {str(j.get('message') or j.get('status') or 'no items')[:80]}"
        except (requests.RequestException, ValueError) as e:
            err = type(e).__name__
        posts = []
        if items is not None:
            posts = reddit_posts_from_rss2json(sub, items, since, min_score, via)
            status[name] = f"ok: {len(posts)} posts"
        else:
            status[name] = f"failed: {err}"
        if not posts:
            data, err2 = reddit_direct_json(sub, time_range)
            name2 = f"Reddit live r/{sub} (reddit.com)"
            if data is not None:
                posts = [p for p in (reddit_post_from_data(d, sub, via, since, min_score) for d in data) if p]
                status[name2] = f"ok: {len(posts)} posts"
            else:
                status[name2] = f"failed: {err2}"
        if not posts:
            name3 = f"Reddit live r/{sub} (Arctic Shift)"
            try:
                posts = reddit_arctic_search(sub, days, since, min_score, via)
            except Exception as e:  # archive fallback must not stop the other subreddits
                posts = []
                status[name3] = f"failed: {type(e).__name__}"
            else:
                status[name3] = f"ok: {len(posts)} posts" if posts else "failed: no posts in archive window"
        out += posts
    if out:
        arc = reddit_arctic_ids([p["id"] for p in out])
        for p in out:
            if p["id"] in arc:
                reddit_apply_details(p, arc[p["id"]])
        arctic_name = "Reddit live details (Arctic Shift)"
        status[arctic_name] = (f"ok: {sum(1 for p in out if p['id'] in arc)} of {len(out)} posts detailed"
                               if arc else "failed: no details")
        out = [p for p in out if not p.pop("_drop", 0)]
        vids = sorted({p["_vvid"] for p in out if p.get("_vvid")})
        infos = {}
        if vids:
            with ThreadPoolExecutor(max_workers=6) as pool:
                infos = dict(zip(vids, pool.map(reddit_video_info, vids)))
        for p in out:
            vv = p.pop("_vvid", None)
            th = p.pop("_thumb", None)
            if vv:
                p["v"] = 1
                if infos.get(vv):
                    p["vid"] = infos[vv]
            if not p.get("img") and th:
                p["img"] = th
    return out


def reddit_found():
    """Collect the posts, merge them with the ones found on earlier runs this week, and save them."""
    rcfg = load(REDDIT_CFG, {})
    subs = [s["name"] for s in rcfg.get("subs", []) if s.get("name")]
    days = {"day": 2, "week": 7, "month": 30}.get(rcfg.get("time", "week"), 7)
    since = NOW - timedelta(days=days)
    old = load(REDDIT_FOUND, {}).get("posts", [])
    before = json.dumps(old, sort_keys=True)
    when_pinned = {q["id"]: q["at"] for q in old if q.get("pinned")}
    fresh = []
    for job in (lambda: reddit_live(rcfg, since), lambda: reddit_from_recaps(rcfg, since),
                lambda: reddit_from_bluesky(subs, since), lambda: reddit_from_hn(subs, since)):
        try:
            fresh += job()
        except Exception as e:  # one way failing must not stop the others
            log(f"  Reddit finder failed: {type(e).__name__}: {e}")
    for p in rcfg.get("pinned", []):
        if isinstance(p, dict) and p.get("id") and p.get("sub"):
            fresh.append(reddit_post(p["sub"], p["id"], p.get("t") or "Pinned post",
                                     parse_time(p.get("at") or when_pinned.get(str(p["id"]).lower())) or NOW,
                                     {"n": "Pinned"}, text=p.get("note", ""), pinned=1))
    posts = {}
    for p in [q for q in old if parse_time(q.get("at")) and parse_time(q["at"]) >= since and not q.get("pinned")] + fresh:
        have = posts.get(p["id"])
        if not have:
            posts[p["id"]] = p
            continue
        for v in p.get("via", []):  # the same post found again: keep each place it was found, and the fuller details
            if all(v.get("u") != w.get("u") for w in have.get("via", [])):
                have.setdefault("via", []).append(v)
        live_new, live_have = bool(p.get("live")), bool(have.get("live"))
        if p.get("t") and (live_new or (p.get("via") and p["via"][0].get("n") == "AINews"
                                        and not live_have and have.get("via") and have["via"][0].get("n") != "AINews")):
            have["t"] = p["t"]  # live Reddit and the newsletter give the real title
        for k in ("text", "notes"):
            if p.get(k) and len(str(p[k])) > len(str(have.get(k) or "")):
                have[k] = p[k]
        if live_new:
            have["live"] = 1
            for k in ("au", "img", "vid", "gal", "link", "dom", "flair", "yt"):
                if p.get(k):
                    have[k] = p[k]
            if "nc" in p:
                have["nc"] = p["nc"]
            if p.get("v"):
                have["v"] = 1
            if p.get("score") is not None:
                have["score"] = p["score"]
                have.pop("sc", None)
        elif not live_have:
            for k in ("img", "yt", "v"):
                if p.get(k) and len(str(p[k])) > len(str(have.get(k) or "")):
                    have[k] = p[k]
            if (p.get("score") or 0) > (have.get("score") or 0):
                have["score"], have["sc"] = p["score"], p.get("sc")
                if not p.get("sc"):
                    have.pop("sc", None)
        if p.get("pinned"):
            have["pinned"] = 1
        if p.get("at") and (not have.get("at") or p["at"] < have["at"]):
            have["at"] = p["at"]
    # pinned first, then every post from the chosen subreddits, then the biggest from other subreddits
    mine = {s.lower() for s in subs}
    ranked = sorted(posts.values(), key=lambda p: (-int(bool(p.get("pinned"))), -int(p["sub"].lower() in mine),
                                                   -(p.get("score") or 0), p["at"]))
    other = [p for p in ranked if not p.get("pinned") and p["sub"].lower() not in mine]
    drop = {p["id"] for p in other[rcfg.get("other_max", 50):]}
    keep = [p for p in ranked if p["id"] not in drop]
    data = {"generated": NOW.isoformat(timespec="minutes"), "posts": keep,
            "sources": {k: v for k, v in status.items() if "Reddit" in k}}
    if json.dumps(keep, sort_keys=True) != before or not REDDIT_FOUND.exists():
        REDDIT_FOUND.parent.mkdir(parents=True, exist_ok=True)
        REDDIT_FOUND.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    by = {}
    for p in keep:
        for v in p["via"]:
            by[v["n"]] = by.get(v["n"], 0) + 1
    log(f"Reddit: {len(keep)} posts found without Reddit ({', '.join(f'{n} via {k}' for k, n in by.items()) or 'none'}); "
        f"{len(fresh)} this run. Sources: {data['sources']}")
    return keep


# ---------------------------------------------------------------- live from X

X_BEARER = "AAAAAAAAAAAAAAAAAAAAANRILgAAAAAAnNwIzUejRCOuH5E6I8xnZz4puTs%3D1Zv7ttfk8LF81IUq16cHjhLTvJu4FA33AGWWjCpTnA"
X_GUEST_URL = "https://api.x.com/1.1/guest/activate.json"
X_TIMELINE_URL = "https://api.x.com/graphql/Gt9no05_46biS7Yii6fUvQ/UserOriginalsTimeline"
X_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
# X's web client requires these persisted query flags; all false gives the public (logged-out) view.
X_FEATURES = [
    "__relay_internal__pv__xclientsfeaturesappviewerisloggedinrelayprovider",
    "__relay_internal__pv__xclientsfeaturestweetcomponentssupplementaryframeenabledrelayprovider",
    "__relay_internal__pv__replydownvoteenabledrelayprovider",
    "__relay_internal__pv__xclientsfeaturestweetcomponentspostctapostctafetchenabledrelayprovider",
    "__relay_internal__pv__xclientsfeaturestweetcomponentsgrokanalyzepostrelayprovider",
    "__relay_internal__pv__xclientsfeaturestranslationgroktranslatedpostenabledrelayprovider",
    "__relay_internal__pv__xclientsfeaturestranslationnoteautotranslationenabledrelayprovider",
    "__relay_internal__pv__brandpartnerlabelenabledrelayprovider",
    "__relay_internal__pv__brandpartnerreviewenabledrelayprovider",
    "__relay_internal__pv__xclientsfeaturestweetcomponentsmediavideochaptersfetchenabledrelayprovider",
    "__relay_internal__pv__composerv2enabledrelayprovider",
    "__relay_internal__pv__xclientsfeaturestweetliveeventpostcontextliveeventpostcontextenabledrelayprovider",
    "__relay_internal__pv__xclientsfeaturestweetsportspostcontextenabledrelayprovider",
    "__relay_internal__pv__timelineuserbioautotranslationrelayprovider",
]
X_CFG = ROOT / "docs" / "x.json"
X_FOUND = Path(os.environ.get("X_FOUND_PATH", ROOT / "docs" / "x_found.json"))
X_ID_RE = re.compile(r"^\d{5,25}$")
X_TCO_RE = re.compile(r"https://t\.co/[A-Za-z0-9]+")
_X = {"session": None}
_X_LOCK = threading.Lock()


def x_int(v):
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return 0


def x_activate():
    """A new guest session for X's public web client."""
    s = requests.Session()
    s.headers.update({
        "User-Agent": X_UA,
        "Authorization": "Bearer " + X_BEARER,
        "Accept": "application/json",
        "Origin": "https://x.com",
        "Referer": "https://x.com/",
    })
    r = s.post(X_GUEST_URL, timeout=20)
    if not r.ok:
        raise ValueError(f"guest token HTTP {r.status_code}")
    tok = str((r.json() or {}).get("guest_token") or "")
    if not tok:
        raise ValueError("no guest token")
    s.headers["x-guest-token"] = tok
    return s


def x_session(force=False):
    with _X_LOCK:
        if force or _X["session"] is None:
            _X["session"] = x_activate()
        return _X["session"]


def x_drop_session():
    with _X_LOCK:
        _X["session"] = None


def x_timeline(handle):
    """Raw response for an account's newest original posts, or (None, error)."""
    v = {"count": 20, "cursor": None, "screenName": handle, "sortByMostLiked": False}
    v.update({f: False for f in X_FEATURES})
    params = {"variables": json.dumps(v, separators=(",", ":"))}
    last = ""
    force = False
    for attempt in range(3):
        try:
            r = x_session(force=force).get(X_TIMELINE_URL, params=params, timeout=25)
            force = False
        except (requests.RequestException, ValueError) as e:
            last = type(e).__name__
            x_drop_session()
            force = True
            time.sleep(1)
            continue
        if r.status_code in (401, 403):
            last = f"HTTP {r.status_code}"
            x_drop_session()
            force = True
            continue
        if r.status_code == 429:
            last = "HTTP 429 (rate limited)"
            time.sleep(10 * (attempt + 1))
            continue
        if not r.ok:
            last = f"HTTP {r.status_code}"
            break
        try:
            j = r.json()
        except ValueError:
            last = "bad JSON"
            continue
        errs = j.get("errors") if isinstance(j, dict) else None
        if errs and not ((j.get("data") or {}).get("user_result_by_screen_name")):
            raw = str(errs).lower()
            if any(k in raw for k in ("bad guest token", "353", "239", "invalid guest")):
                last = "guest token rejected"
                x_drop_session()
                force = True
                continue
            first = errs[0] if isinstance(errs, list) and errs else errs
            msg = first.get("message") if isinstance(first, dict) else first
            return None, str(msg or "API error")[:100]
        return j, ""
    return None, last or "no answer"


def x_media_video(m):
    """{mp4, hls, thumb, w, h, ms} for an X video or animated GIF entity."""
    vi = m.get("video_info") if isinstance(m.get("video_info"), dict) else {}
    mp4s, hls = [], ""
    for v in vi.get("variants") or []:
        if not isinstance(v, dict):
            continue
        u = str(v.get("url") or "")
        if not u.startswith("https://"):
            continue
        ct = str(v.get("content_type") or "").lower()
        if "mpegurl" in ct or ".m3u8" in u:
            hls = hls or u
        elif ct == "video/mp4" or u.split("?")[0].endswith(".mp4"):
            mp4s.append((x_int(v.get("bitrate")), u))
    if not mp4s and not hls:
        return None
    out = {}
    if mp4s:
        # 720p is plenty for the card; take the best under ~3 Mbps, else the smallest stream.
        under = [x for x in mp4s if x[0] and x[0] <= 3000000]
        pick = max(under, key=lambda x: x[0]) if under else min(mp4s, key=lambda x: x[0] or 10 ** 12)
        out["mp4"] = pick[1]
    if hls:
        out["hls"] = hls
    thumb = str(m.get("media_url_https") or "")
    if thumb.startswith("https://"):
        out["thumb"] = thumb
    oi = m.get("original_info") if isinstance(m.get("original_info"), dict) else {}
    if x_int(oi.get("width")):
        out["w"] = x_int(oi.get("width"))
    if x_int(oi.get("height")):
        out["h"] = x_int(oi.get("height"))
    ms = x_int(vi.get("duration_millis"))
    if ms:
        out["ms"] = ms
    if m.get("type") == "animated_gif":
        out["gif"] = 1
    return out


def x_clean_text(t, has_media=False):
    """(text, outside links, t.co map): full text with t.co links expanded and media/quote links removed."""
    note = (((t.get("note_tweet") or {}).get("note_tweet_results") or {}).get("result") or {})
    ft = str((t.get("details") or {}).get("full_text") or "")
    nt = str(note.get("text") or "") if isinstance(note, dict) else ""
    raw = nt if len(nt) > len(ft) else ft
    mapping = {}
    for src in (t.get("url_entities") or [], ((note.get("entity_set") or {}).get("urls") or []) if isinstance(note, dict) else [],
                ((t.get("legacy") or {}).get("entities") or {}).get("urls") or []):
        if not isinstance(src, list):
            continue
        for e in src:
            if isinstance(e, dict):
                u, ex = str(e.get("url") or ""), str(e.get("expanded_url") or "")
                if u.startswith("https://t.co/") and ex.startswith("https://"):
                    mapping[u] = ex
    q = t.get("quoted_tweet_results") if isinstance(t.get("quoted_tweet_results"), dict) else {}
    qr = q.get("result") if isinstance(q.get("result"), dict) else {}
    qid = str(q.get("rest_id") or qr.get("rest_id") or "")
    qlink = str(((t.get("legacy") or {}).get("quoted_status_permalink") or {}).get("expanded") or "")
    links, parts, pos = [], [], 0
    for m in X_TCO_RE.finditer(raw):
        parts.append(raw[pos:m.start()])
        pos = m.end()
        tok = m.group(0)
        ex = mapping.get(tok, "")
        if not ex:
            if has_media or t.get("card"):
                continue  # the attachment's own t.co link
            parts.append(tok)
            continue
        if (qid and qid in ex and "/status/" in ex) or ex == qlink:
            continue  # the quoted post shows as a quote block
        if "/i/article/" in ex and t.get("article"):
            continue  # the article shows with its own title and preview
        parts.append(ex)
        host = (urlsplit(ex).netloc or "").lower()
        if host and not any(host == x or host.endswith("." + x) for x in ("x.com", "twitter.com", "t.co")):
            if ex not in links:
                links.append(ex)
    parts.append(raw[pos:])
    text = "".join(parts)
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"[ \t]{2,}", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text, links, mapping


def x_card(t, mapping, links):
    c = t.get("card")
    if not isinstance(c, dict):
        return None
    leg = c.get("legacy") if isinstance(c.get("legacy"), dict) else {}
    bv = {}
    for b in leg.get("binding_values") or []:
        if isinstance(b, dict) and b.get("key") and isinstance(b.get("value"), dict):
            bv[str(b["key"])] = b["value"]

    def sv(k):
        return str((bv.get(k) or {}).get("string_value") or "").strip()

    title, desc, domain, card_url = sv("title"), sv("description"), sv("domain"), sv("card_url")
    url = mapping.get(card_url, "")
    if not url and card_url.startswith("https://") and card_url.rstrip("/") not in ("https://x.com", "https://twitter.com"):
        url = card_url  # a t.co card link still redirects to the card's page
    if not url and links:
        url = links[0]
    if url.startswith("https://") and not domain:
        domain = urlsplit(url).netloc.lower()
    img = ""
    keys = ("photo_image_full_size_large", "photo_image_full_size", "photo_image_full_size_original",
            "summary_photo_image_large", "summary_photo_image", "summary_photo_image_original",
            "thumbnail_image_large", "thumbnail_image", "thumbnail_image_original",
            "player_image_large", "player_image", "player_image_original")
    for k in keys:
        iv = (bv.get(k) or {}).get("image_value")
        iu = str(iv.get("url") or "") if isinstance(iv, dict) else ""
        if iu.startswith("https://"):
            img = iu
            break
    if not img:
        for v in bv.values():
            iv = v.get("image_value") if isinstance(v, dict) else None
            iu = str((iv or {}).get("url") or "") if isinstance(iv, dict) else ""
            if iu.startswith("https://"):
                img = iu
                break
    if not (title or desc or img):
        return None
    return {"title": title[:200], "desc": desc[:500], "img": img, "u": url,
            "dom": domain.lower().removeprefix("www.")[:60]}


def x_article(t):
    a = t.get("article")
    if not isinstance(a, dict):
        return None
    ar = ((a.get("article_results") or {}).get("result") or {}) if isinstance(a.get("article_results"), dict) else {}
    if not isinstance(ar, dict) or not ar:
        return None
    title = str(ar.get("title") or "").strip()[:200]
    desc = str(ar.get("preview_text") or "").strip()[:600]
    cover = ""
    cm = ((ar.get("cover_media_results") or {}).get("result") or {}) if isinstance(ar.get("cover_media_results"), dict) else {}
    mi = cm.get("media_info") if isinstance(cm, dict) else {}
    if isinstance(mi, dict) and str(mi.get("original_img_url") or "").startswith("https://"):
        cover = str(mi["original_img_url"])
    rid = str(ar.get("rest_id") or "")
    url = f"https://x.com/i/article/{rid}" if rid else ""
    return {"title": title, "desc": desc, "img": cover, "u": url} if (title or desc or cover) else None


def x_quote(t):
    q = t.get("quoted_tweet_results")
    if not isinstance(q, dict):
        return None
    qr = q.get("result") if isinstance(q.get("result"), dict) else {}
    if not qr:
        return None
    if qr.get("__typename") == "TweetWithVisibilityResults":
        qr = qr.get("tweet") or {}
    qid = str(qr.get("rest_id") or q.get("rest_id") or "")
    if not X_ID_RE.fullmatch(qid):
        return None
    user = (((qr.get("core") or {}).get("user_results") or {}).get("result") or {})
    uc = user.get("core") if isinstance(user, dict) and isinstance(user.get("core"), dict) else {}
    sn = str(uc.get("screen_name") or "").strip()
    an = str(uc.get("name") or sn).strip()
    media = [m for m in (qr.get("media_entities2") or []) if isinstance(m, dict)]
    img = next((str(m.get("media_url_https")) for m in media if str(m.get("media_url_https") or "").startswith("https://")), "")
    text, _, _ = x_clean_text(qr, has_media=bool(media))
    if not text and not img:
        return None
    return {"h": sn, "an": an, "t": text[:700], "u": f"https://x.com/{sn}/status/{qid}" if sn else f"https://x.com/i/status/{qid}",
            "img": img}


def x_post_from_tweet(t, handle, since=None, min_likes=0):
    """One X post from a UserOriginalsTimeline tweet result (full text, links, media, quote, card, article)."""
    if not isinstance(t, dict):
        return None
    if t.get("__typename") == "TweetWithVisibilityResults":
        t = t.get("tweet") or t
    tid = str(t.get("rest_id") or "")
    if not X_ID_RE.fullmatch(tid):
        return None
    details = t.get("details") if isinstance(t.get("details"), dict) else {}
    ms = x_int(details.get("created_at_ms"))
    if not ms:
        return None
    try:
        when = datetime.fromtimestamp(ms / 1000, UTC)
    except (ValueError, OSError, OverflowError):
        return None
    if since and when < since:
        return None
    if isinstance(t.get("legacy"), dict) and t["legacy"].get("possibly_sensitive"):
        return None
    counts = t.get("counts") if isinstance(t.get("counts"), dict) else {}
    likes = x_int(counts.get("favorite_count"))
    if likes < min_likes:
        return None
    user = (((t.get("core") or {}).get("user_results") or {}).get("result") or {})
    if not isinstance(user, dict):
        user = {}
    if user.get("__typename") == "UserWithVisibilityResults":
        user = user.get("user") or user
    uc = user.get("core") if isinstance(user.get("core"), dict) else {}
    sn = str(uc.get("screen_name") or handle or "").strip()
    an = str(uc.get("name") or sn).strip()
    av = user.get("avatar") if isinstance(user.get("avatar"), dict) else {}
    avatar = str(av.get("image_url") or "")
    media = [m for m in (t.get("media_entities2") or []) if isinstance(m, dict)]
    photos, vid = [], None
    for m in media:
        if m.get("type") == "photo":
            u = str(m.get("media_url_https") or "")
            if u.startswith("https://") and u not in photos:
                photos.append(u)
        elif m.get("type") in ("video", "animated_gif") and vid is None:
            vid = x_media_video(m)
    text, links, mapping = x_clean_text(t, has_media=bool(media))
    card = x_card(t, mapping, links)
    art = x_article(t)
    if art and not text:
        text = "\n\n".join(x for x in (art["title"], art["desc"]) if x)
    if len(text) > 3200:
        text = text[:3190].rstrip() + "…"
    img = photos[0] if photos else (str(vid.get("thumb") or "") if vid else "")
    if not img and card:
        img = card.get("img") or ""
    if not img and art:
        img = art.get("img") or ""
    link = links[0] if links else ""
    dom = ""
    if link:
        dom = str((card or {}).get("dom") or "") or urlsplit(link).netloc.lower().removeprefix("www.")
    yt = ""
    if link:
        ym = YT_RE.search(link)
        yt = ym.group(1) if ym else ""
    p = {
        "id": tid, "h": sn, "an": an, "at": when.isoformat(timespec="minutes"),
        "u": f"https://x.com/{sn}/status/{tid}" if sn else f"https://x.com/i/status/{tid}",
        "t": re.sub(r"\s+", " ", text).strip()[:140] or (art["title"] if art else "") or f"Post by @{handle}",
        "text": text, "likes": likes, "replies": x_int(counts.get("reply_count")),
        "reposts": x_int(counts.get("retweet_count")), "quotes": x_int(counts.get("quote_count")),
        "views": x_int((t.get("views") or {}).get("count")) if isinstance(t.get("views"), dict) else 0,
        "live": 1,
    }
    if avatar.startswith("https://"):
        p["av"] = avatar
    if img:
        p["img"] = img
    if len(photos) > 1:
        p["gal"] = photos[:10]
    if vid:
        p["vid"] = vid
    if link:
        p["link"], p["dom"] = link, dom[:60]
    if yt:
        p["yt"] = yt
    if card and (card.get("u") or card.get("title")):
        p["card"] = card
    if art:
        p["art"] = art
    q = x_quote(t)
    if q:
        p["q"] = q
    return p


def x_handles(xcfg):
    out = []
    for a in xcfg.get("accounts") or []:
        h = str((a.get("handle") if isinstance(a, dict) else a) or "").strip().lstrip("@")
        if re.fullmatch(r"[A-Za-z0-9_]{1,15}", h):
            out.append(h)
    return out


def x_live(xcfg, since):
    """Fetch each configured account's newest original posts from X's public web client."""
    out, xst, seen = [], {}, set()
    accts = xcfg.get("accounts") or []
    default_min = x_int(xcfg.get("min"))
    for i, a in enumerate(accts):
        if isinstance(a, dict):
            handle = str(a.get("handle") or "").strip().lstrip("@")
            mn = x_int(a.get("min")) if a.get("min") is not None else default_min
        else:
            handle = str(a or "").strip().lstrip("@")
            mn = default_min
        if not re.fullmatch(r"[A-Za-z0-9_]{1,15}", handle):
            continue
        name = f"X live @{handle}"
        got, xst[name] = x_account(handle, since, mn)
        for p in got:
            if p["id"] not in seen:
                seen.add(p["id"])
                out.append(p)
        if i < len(accts) - 1:
            time.sleep(0.3)
    return out, xst


def x_account(handle, since, min_likes=0):
    """One account's newest original posts: (posts, status line)."""
    try:
        j, err = x_timeline(handle)
        if j is None:
            return [], f"failed: {err}"
        res = (((j.get("data") or {}).get("user_result_by_screen_name") or {}).get("result") or {})
        typ = res.get("__typename") if isinstance(res, dict) else None
        if typ != "User":
            return [], f"failed: {typ or 'account not found'}"
        tl = (res.get("profile_user_originals_timeline") or {}).get("timeline") or {}
        tweets = []
        for ins in tl.get("instructions") or []:
            if not isinstance(ins, dict):
                continue
            ents = list(ins.get("entries") or [])
            if isinstance(ins.get("entry"), dict):
                ents.append(ins["entry"])
            for e in ents:
                if not isinstance(e, dict):
                    continue
                tr = ((((e.get("content") or {}).get("itemContent") or {}).get("tweet_results") or {}).get("result")) or {}
                if isinstance(tr, dict) and tr.get("__typename") == "TweetWithVisibilityResults":
                    tr = tr.get("tweet") or {}
                if isinstance(tr, dict) and tr.get("rest_id"):
                    tweets.append(tr)
        got = [p for p in (x_post_from_tweet(t, handle, since=since, min_likes=min_likes) for t in tweets) if p]
        return got, f"ok: {len(got)} posts"
    except Exception as e:
        log(f"  X @{handle} failed: {type(e).__name__}: {e}")
        return [], f"failed: {type(e).__name__}"


def x_found():
    """Refresh the configured X accounts, merge with the last two weeks already saved, and save them."""
    xcfg = load(X_CFG, {})
    days = max(1, x_int(xcfg.get("days")) or 14)
    since = NOW - timedelta(days=days)
    handles = {h.lower() for h in x_handles(xcfg)}
    old = load(X_FOUND, {}).get("posts", [])
    before = json.dumps(old, sort_keys=True)
    fresh, xst = [], {}
    try:
        fresh, xst = x_live(xcfg, since)
    except Exception as e:  # keep the old posts and let the next run try again
        xst = {"X live": f"failed: {type(e).__name__}: {e}"}
        log(f"  X finder failed: {type(e).__name__}: {e}")
    posts = {}
    for p in old if isinstance(old, list) else []:
        if not isinstance(p, dict) or not X_ID_RE.fullmatch(str(p.get("id") or "")):
            continue
        if handles and str(p.get("h") or "").lower() not in handles:
            continue
        when = parse_time(p.get("at"))
        if when and when >= since:
            posts[str(p["id"])] = p
    for p in fresh:
        posts[p["id"]] = p
    keep = sorted(posts.values(), key=lambda p: (-(p.get("likes") or 0), p.get("at") or ""))
    data = {"generated": NOW.isoformat(timespec="minutes"), "posts": keep, "sources": xst}
    if json.dumps(keep, sort_keys=True) != before or not X_FOUND.exists():
        X_FOUND.parent.mkdir(parents=True, exist_ok=True)
        X_FOUND.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    ok = sum(1 for s in xst.values() if s.startswith("ok"))
    bad = [k for k, s in xst.items() if s.startswith("failed")]
    log(f"X: {len(keep)} posts from {ok} of {len(xst)} accounts; {len(fresh)} this run; "
        f"{len(bad)} failed: {', '.join(bad)[:300] or 'none'}")
    return keep


# ---------------------------------------------------------------- voices: what important AI people say
#
# config/people.json lists the people. Each run collects their takes into docs/voices.json: their own X posts
# (every six hours, like the rest of X), their blog or podcast posts, and stories on the site that name them in the
# headline (interviews and talks count separately from news about them). No AI model is used. 'w' is a take's
# weight: blogs, talks and news by kind and attention, X posts by likes against that person's usual likes.
# The site divides it by age (half every VOICE_HALF_LIFE_H hours) to order the takes.

PEOPLE_CFG = Path(os.environ.get("PEOPLE_PATH", ROOT / "config" / "people.json"))
VOICES = Path(os.environ.get("VOICES_PATH", ROOT / "docs" / "voices.json"))
VOICE_HALF_LIFE_H = 72
TALK_RE = re.compile(r"podcast|interview|youtube|dwarkesh|lex fridman|latent space|no priors|big technology|hard fork|"
                     r"decoder|20vc|acquired|stratechery|fireside|keynote|in conversation|sits down|talks (?:to|with)|"
                     r"\bon (?:the )?(?:show|pod)|episode", re.I)


def person_re(p):
    names = p.get("names") or [p["n"].split()[-1]]
    return re.compile(r"(?<![\w-])(?:" + "|".join(re.escape(n) for n in names) + r")(?![\w-])")


def entry_time(e):
    t = e.get("published_parsed") or e.get("updated_parsed")
    return datetime(*t[:6], tzinfo=UTC) if t else None


def voice_feed(p, url, since):
    """A person's blog or podcast posts since 'since'."""
    name = f"Voices · {p['n']}"
    r = get(url, name, timeout=20, headers={"User-Agent": "Mozilla/5.0 (ai-news voices)"})
    d = feedparser.parse(r.content) if r is not None else relayed(url, name) if "403" in status.get(name, "") else None
    if d is None:
        return []
    out = []
    for e in d.entries[:20]:
        when = entry_time(e)
        link = str(e.get("link") or "")
        if not when or when < since or when > NOW + timedelta(hours=2) or not link.startswith("http"):
            continue
        title = text_of(e.get("title") or "", 220)
        raw = e.get("summary") or ((e.get("content") or [{}])[0] or {}).get("value") or ""
        body = text_of(raw, 700)
        if p.get("ai_only") is False and not AI_RE.search(f"{title} {body}"):
            continue
        if p.get("skip") and re.search(p["skip"], title, re.I):
            continue
        out.append({"id": "b" + item_id(link), "p": p["id"], "k": "talk" if p.get("talk") else "blog", "t": title,
                    "x": body, "u": link, "at": when.isoformat(timespec="minutes"),
                    "src": text_of(d.feed.get("title") or "", 60)})
    status[name] = f"ok: {len(out)} posts"
    return out


def voice_x(p, posts):
    """A person's X posts as takes. Posts that aren't about AI and short replies are left out."""
    out = []
    for x in posts:
        text = str(x.get("text") or x.get("t") or "")
        card = str((x.get("card") or {}).get("title") or "")
        # an AI leader's post counts when it, its link or its link's title is about AI, or when it went far
        # (Sam Altman's 'The rank conjecture of Birch and Swinnerton-Dyer…' names no AI word)
        if not about_ai(f"{text} {card}", str(x.get("link") or "")) and int(x.get("likes") or 0) < 2000:
            continue
        if len(text) < 60 and not x.get("img") and not x.get("vid"):
            continue
        out.append({"id": "x" + str(x["id"]), "p": p["id"], "k": "x", "t": "", "x": text[:900], "u": x.get("u") or "",
                    "at": x.get("at") or "", "likes": x_int(x.get("likes")),
                    "rp": x_int(x.get("reposts")) + x_int(x.get("quotes")), "views": x_int(x.get("views")),
                    "img": x.get("img") or "", "vid": x.get("vid") or None})
    return out


def voice_weights(takes, items):
    """'w' for every take (see the note above)."""
    att = {i["id"]: i.get("att") or 0 for i in items}
    logs = {}
    for t in takes:
        if t["k"] == "x":
            logs.setdefault(t["p"], []).append(math.log10(1 + (t.get("likes") or 0)))
    med = {k: sorted(v)[len(v) // 2] for k, v in logs.items()}
    for t in takes:
        if t["k"] == "x":
            lk = math.log10(1 + (t.get("likes") or 0))
            w = 0.6 * max(0.0, lk - math.log10(50)) + max(-1.0, min(1.0, lk - med.get(t["p"], lk)))
            w += 0.4 if len(t.get("x") or "") >= 280 else 0
        elif t["k"] in ("blog", "talk"):
            w = 2.2 if t["k"] == "talk" else 2.0
        else:
            w = 1.0 + min(3.0, 0.4 * att.get(t.get("sid"), 0))
        t["w"] = round(w, 2)


def build_voices(feed):
    """Collect the takes and write docs/voices.json."""
    cfg = load(PEOPLE_CFG, {})
    people = [p for p in cfg.get("people") or [] if isinstance(p, dict) and p.get("id") and p.get("n")]
    if not people:
        return
    days = int(cfg.get("days") or 21)
    since = NOW - timedelta(days=days)
    old = load(VOICES, {})
    byid = {p["id"]: p for p in people}

    def still_wanted(t):  # saved takes go through today's rules again, so a changed rule cleans up old ones too
        p = byid.get(t.get("p"))
        if not p or (parse_time(t.get("at")) or since) < since:
            return False
        if t.get("k") == "x":
            return bool(AI_RE.search(t.get("x") or "")) or int(t.get("likes") or 0) >= 2000
        if t.get("k") in ("blog", "talk") and not t.get("sid") and p.get("skip"):
            return not re.search(p["skip"], t.get("t") or "", re.I)
        return not str(t.get("id", "")).startswith("n")  # news takes are rebuilt from the feed below

    takes = {t["id"]: t for t in old.get("takes") or [] if isinstance(t, dict) and t.get("id") and still_wanted(t)}
    avatars = {p["id"]: p.get("av") for p in old.get("people") or [] if isinstance(p, dict) and p.get("av")}

    # X: accounts the From X list already follows come from x_found.json; the others are asked here, every six hours
    found = {}
    for x in load(X_FOUND, {}).get("posts") or []:
        if isinstance(x, dict):
            found.setdefault(str(x.get("h") or "").lower(), []).append(x)
    x_due = MODE == "normal" or NOW.hour % 6 < 2 or os.environ.get("X_EVERY_RUN") == "1"
    asked = 0
    for p in people:
        h = str(p.get("x") or "")
        if not h:
            continue
        posts = found.get(h.lower())
        if posts is None and x_due:
            posts, st = x_account(h, since, 10)
            status[f"Voices · X @{h}"] = st
            asked += 1
            time.sleep(0.3)
        for x in posts or []:
            if x.get("av") and not avatars.get(p["id"]):
                avatars[p["id"]] = re.sub(r"_normal(\.\w+)$", r"_200x200\1", x["av"])
        for t in voice_x(p, posts or []):
            takes[t["id"]] = t

    # blogs and podcasts, read in parallel
    jobs = [(p, u) for p in people for u in p.get("feeds") or []]
    with ThreadPoolExecutor(6) as ex:
        for got in ex.map(lambda pu: safely(lambda: voice_feed(pu[0], pu[1], since)) or [], jobs):
            for t in got:
                takes[t["id"]] = {**takes.get(t["id"], {}), **t}

    # stories on the site that name a person in the headline; podcast episodes also count for the guests they name
    res = {p["id"]: person_re(p) for p in people}
    items = feed.get("items") or []
    for i in items:
        for p in people:
            if res[p["id"]].search(i.get("t") or ""):
                src = str(i.get("src") or "")
                talk = TALK_RE.search(i.get("t") or "") or i.get("yt") or re.search(r"youtube|podcast", src, re.I)
                kind = "talk" if talk and not src.startswith("X via") else "news"
                takes["n" + i["id"] + p["id"]] = {"id": "n" + i["id"] + p["id"], "p": p["id"], "k": kind, "t": i["t"],
                                                  "x": i.get("s") or "", "u": i["u"], "at": i["d"], "sid": i["id"],
                                                  "src": re.sub(r" \(via Google News\)$", "", str(i.get("src") or ""))}
    for t in list(takes.values()):
        if t["k"] == "talk" and not t.get("via"):
            for p in people:
                if p["id"] != t["p"] and res[p["id"]].search(t.get("t") or ""):
                    k = t["id"] + "-" + p["id"]
                    takes[k] = {**t, "id": k, "p": p["id"], "via": t["p"]}

    keep = sorted(takes.values(), key=lambda t: t.get("at") or "", reverse=True)
    voice_weights(keep, items)
    out = {"generated": NOW.isoformat(timespec="minutes"), "half_life_h": VOICE_HALF_LIFE_H,
           "groups": cfg.get("groups") or {},
           "people": [{k: v for k, v in {"id": p["id"], "n": p["n"], "r": p.get("r", ""), "g": p.get("group", ""),
                                          "x": p.get("x", ""), "av": avatars.get(p["id"], "")}.items() if v}
                      for p in people],
           "takes": keep}
    VOICES.parent.mkdir(parents=True, exist_ok=True)
    VOICES.write_text(json.dumps(out, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    kinds = {}
    for t in keep:
        kinds[t["k"]] = kinds.get(t["k"], 0) + 1
    log(f"Voices: {len(keep)} takes from {len({t['p'] for t in keep})} people {kinds}; asked X for {asked} accounts")


def voices_safely(feed):
    try:
        build_voices(feed)
    except Exception as e:  # the news must still be saved
        log(f"Voices failed: {type(e).__name__}: {e}")


def frontier_safely(feed, state):
    """docs/frontier.json: the frontier models with what people made, where they break and what they say, and
    what AI is solving in each field (scripts/frontier.py; no AI model)."""
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import frontier
        frontier.build(sys.modules[__name__], feed, state)
    except Exception as e:  # the news must still be saved
        import traceback
        log(f"Frontier failed: {type(e).__name__}: {e}\n{traceback.format_exc()[-1500:]}")


def events_safely(feed, state, ready=False):
    """docs/today.json: the events that matter now (scripts/events.py). The free AI model joins groups about one event and
    writes a sentence on each; it gets a few minutes and calls of its own, and the page is complete without it."""
    global AI_MINUTES
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import events
        model = bool(API_KEY or os.environ.get("AI_FAKE")) and os.environ.get("WRITE_UP_NEXT") != "1"
        if model:
            try:
                if not ready:
                    check_model()
                if "daily" not in str(CALLS["out"]):
                    CALLS["out"] = ""
                    CALLS["max"] = CALLS["n"] + 14
                    AI_MINUTES = (time.monotonic() - START) / 60 + (3 if ready else 7)
            except SystemExit as e:
                log(f"Today: no AI model this run ({e})")
                model = False
        events.build(sys.modules[__name__], feed, state, model)
    except Exception as e:  # the news must still be saved
        import traceback
        log(f"Today failed: {type(e).__name__}: {e}\n{traceback.format_exc()[-1500:]}")


# ---------------------------------------------------------------- main

def load(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return default


# ---------------------------------------------------------------- ranking and new stories without a model
#
# Importance is measured, not judged: every story gets signals that anyone can check (Hacker News points and
# comments, how many outlets covered it, Reddit upvotes and X likes for it, upvotes, stars and likes where it was
# posted, whether it comes from the maker itself, and its leaderboard rank). 'att' is the attention score made from
# them; the site divides it by age (half of it every RANK_HALF_LIFE_H hours) to rank what matters now.
# The same formula is in docs/index.html (attention()); change both together.

RANK_HALF_LIFE_H = 48
RANK_VERSION = 1
REPUTABLE_HOSTS = ("reuters.com", "bloomberg.com", "ft.com", "wsj.com", "nytimes.com", "theinformation.com", "axios.com",
                   "semafor.com", "theverge.com", "techcrunch.com", "wired.com", "arstechnica.com", "cnbc.com",
                   "technologyreview.com", "spectrum.ieee.org", "scmp.com", "apnews.com", "bbc.co.uk", "bbc.com",
                   "theguardian.com", "economist.com", "nature.com", "science.org")
SIGNAL_RES = {"pu": re.compile(r"([\d,]+) upvotes on Hugging Face"), "gs": re.compile(r"with ([\d,]+) stars"),
              "hl": re.compile(r"Likes: ([\d,]+)"), "hp": re.compile(r"([\d,]+) points, [\d,]+ comments on Hacker News"),
              "hc": re.compile(r"[\d,]+ points, ([\d,]+) comments on Hacker News")}
STOP_WORDS = set("a an the and or of to in on for with by from at as is are its it this that new now how why what "
                 "into over after says say will can just more than".split())


def host_of(url):
    return urlsplit(url or "").netloc.lower().removeprefix("www.")


def source_tier(i):
    """2: the maker's own page or blog; 1: a reputable newsroom; 0: anything else (aggregators, posts, forums)."""
    host = host_of(i.get("u"))
    if host.endswith(MAKER_HOSTS) or host in ("huggingface.co", "github.com", "arxiv.org"):
        return 2
    if host.endswith(REPUTABLE_HOSTS) or any(h in (i.get("src") or "") for h in ("Reuters", "Bloomberg", "Financial Times")):
        return 1
    return 0


def attention(sig):
    """The attention score of a story from its signals (see the comment above)."""
    lg = lambda v: math.log10(1 + max(0.0, float(v or 0)))
    a = (1.0 * lg(sig.get("hp")) + 0.5 * lg(sig.get("hc")) + 0.8 * lg(sig.get("rd")) + 0.6 * lg((sig.get("xl") or 0) / 10)
         + 0.5 * lg(sig.get("pu")) + 0.4 * lg((sig.get("gs") or 0) / 10) + 0.4 * lg((sig.get("hl") or 0) / 10)
         + 1.4 * math.log2(max(1, sig.get("cov") or 1)) + (0, 0.6, 1.0)[sig.get("tier") or 0])
    fr = sig.get("fr") or 0
    if fr:
        a += 1.2 if fr <= 3 else 0.8 if fr <= 5 else 0.4
    return round(a, 3)


def text_signals(text):
    """Counts the source itself printed (Hacker News points, Hugging Face upvotes and likes, GitHub stars)."""
    out = {}
    for k, rx in SIGNAL_RES.items():
        m = rx.search(text or "")
        if m:
            out[k] = int(m.group(1).replace(",", ""))
    return out


def hn_signal(url):
    """(points, comments, item id) of the best Hacker News thread for exactly this address, or None."""
    want = norm_url(url)
    if not want or "news.ycombinator.com" in want:
        return None
    try:
        r = HTTP.get("https://hn.algolia.com/api/v1/search", timeout=15, params={
            "query": want.removeprefix("https://"), "restrictSearchableAttributes": "url", "tags": "story", "hitsPerPage": 5})
        hits = [h for h in r.json().get("hits", []) if h.get("url") and norm_url(h["url"]) == want]
    except (requests.RequestException, ValueError):
        return None
    if not hits:
        return (0, 0, "")
    h = max(hits, key=lambda h: h.get("points") or 0)
    return (h.get("points") or 0, h.get("num_comments") or 0, h.get("objectID") or "")


def title_words(t):
    t = re.sub(r"^(?:show hn|ask hn|\[ainews\])\s*:?\s*", "", plain(t or ""))
    return {w for w in re.findall(r"[a-z0-9][a-z0-9.\-]*", t) if w not in STOP_WORDS and (len(w) > 1 or w.isdigit())}


COMMON_WORDS = set("ai model models agent agents agentic llm llms open source data launch launches launched release releases "
                   "released chatgpt app apps tool tools new update updates company startup tech google openai".split())


def same_story(words, mn, item):
    """Is a headline (its words) about the same event as a story already on the site? Either most words are shared,
    or a short headline ('Gemini Helium', 'Mistral 5 Nano and Flash') is wholly inside the other one and names
    something more specific than 'AI model'."""
    if item.get("mn") and len(item["mn"]) >= 5 and mn and model_key(mn) == model_key(item["mn"]):
        return True
    other = item.setdefault("_w", title_words(item["t"]))
    shared = words & other
    short = min(len(words), len(other))
    if len(shared) >= 4 and len(shared) / max(1, short) >= 0.6:
        return True
    return 2 <= short <= 4 and len(shared) == short and len(shared - COMMON_WORDS) >= 1 and \
        any(not w.isdigit() for w in shared - COMMON_WORDS)


def rank_items(items, state):
    """Measure every story's signals and its attention score. Free: no model calls."""
    hn_cache = state.setdefault("hn", {})
    week = (NOW - timedelta(days=7)).isoformat()
    now_ts = int(NOW.timestamp())

    def stale(i):  # new stories are checked on every run, older ones twice a day, and after a week no more
        got = hn_cache.get(i["id"])
        age = (NOW - (parse_time(i["d"]) or NOW)).total_seconds() / 3600
        return i["d"] >= week and (not got or now_ts - got[3] > (3000 if age < 48 else 43000))
    todo = [i for i in items if stale(i)][:300]

    deadline = time.monotonic() + 240

    def look(i):
        if time.monotonic() > deadline:
            return  # the rest is checked on the next run
        got = hn_signal(i["u"])
        if got is not None:
            hn_cache[i["id"]] = [got[0], got[1], got[2], now_ts]
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(look, todo))
    state["hn"] = {k: v for k, v in hn_cache.items() if now_ts - v[3] < 14 * 86400}

    rposts = load(REDDIT_FOUND, {}).get("posts", [])
    xposts = load(X_FOUND, {}).get("posts", [])
    rd_by_url, x_by_url = {}, {}
    for p in rposts:
        if p.get("link"):
            rd_by_url[norm_url(p["link"])] = max(rd_by_url.get(norm_url(p["link"]), 0), int(p.get("score") or 0))
    for p in xposts:
        for u in [p.get("link"), (p.get("card") or {}).get("u"), (p.get("art") or {}).get("u")]:
            if u:
                x_by_url[norm_url(u)] = max(x_by_url.get(norm_url(u), 0), int(p.get("likes") or 0))

    def mentions(posts, name, field, count):
        rx = re.compile(r"(?<![\w.])" + re.escape(name) + r"(?![\w])", re.I)
        return max([int(p.get(count) or 0) for p in posts if rx.search(str(p.get(field) or "") + " " + str(p.get("text") or ""))]
                   or [0])

    for i in items:
        old = i.get("sig") or {}
        sig = {k: old[k] for k in ("pu", "gs", "hl") if old.get(k)}  # counts printed by the source when it was found
        urls = [norm_url(i["u"])] + [norm_url(m["u"]) for m in i.get("more") or [] if m.get("u")]
        h = hn_cache.get(i["id"])
        hp, hc = max(h[0] if h else 0, old.get("hp", 0)), max(h[1] if h else 0, old.get("hc", 0))  # points only grow
        if h and h[2] and not i.get("hn") and h[0] >= 20:
            i["hn"] = f"https://news.ycombinator.com/item?id={h[2]}"
        sig.update({k: v for k, v in (("hp", hp), ("hc", hc)) if v})
        rd = max([rd_by_url.get(u, 0) for u in urls] + [0])
        xl = max([x_by_url.get(u, 0) for u in urls] + [0])
        if i.get("mn") and len(i["mn"]) >= 5 and re.search(r"\d", i["mn"]):  # posts naming the model with its version
            rd = max(rd, mentions(rposts, i["mn"], "t", "score"))
            xl = max(xl, mentions(xposts, i["mn"], "text", "likes"))
        if rd:
            sig["rd"] = rd
        if xl:
            sig["xl"] = xl
        cov = len({host_of(u) for u in urls if u}) or 1
        if cov > 1:
            sig["cov"] = cov
        tier = source_tier(i)
        if tier:
            sig["tier"] = tier
        if (i.get("fr") or {}).get("rank"):
            sig["fr"] = int(i["fr"]["rank"])
        i["sig"] = sig
        i["att"] = attention(sig)
        i.pop("_w", None)
    log(f"Ranked {len(items)} stories from their signals; Hacker News checked for {len(todo)} ({elapsed()})")


# words that move a story with no section hint (or a general one) into a section, checked in this order
SECTION_RULES = [
    ("robotics", re.compile(r"\brobot\w*|humanoid|self-driving|robotaxi|waymo|unitree|boston dynamics|figure ai|"
                            r"embodied|autonomous (?:vehicle|driving|car)|drone", re.I)),
    ("models", re.compile(r"\b(?:launch|releas|introduc|unveil|announc|debut|open-sourc|ship)\w*\b.{0,60}\bmodels?\b|"
                          r"\bmodels?\b.{0,40}\b(?:launch|releas|introduc|unveil|debut)\w*|"
                          r"text-to-(?:image|video|speech|music)|enters the .{0,40} top 10", re.I)),
    ("research", re.compile(r"\bpaper\b|arxiv|researchers?\b|\bstudy\b|we propose|\bnew method\b", re.I)),
    ("people", re.compile(r"\binterview|podcast|\bin conversation\b|keynote|fireside", re.I)),
    ("opensource", re.compile(r"open[- ]source|\bgithub\b|\blibrary\b|\bframework\b|\bsdk\b|\bcli\b|toolkit", re.I)),
]
MODALITY_RULES = [("video", r"\bvideo"), ("image", r"\bimage|text-to-image|photo"), ("audio", r"speech|voice|music|audio|tts\b"),
                  ("robotics", r"robot|embodied|vla\b"), ("3d", r"\b3d\b|world model"), ("text", r".")]
JUNK_RE = re.compile(r"\b(?:\d+% off|black friday|prime day|coupon|on sale\b|sponsored|webinar|hiring|job opening|giveaway|"
                     r"(?:\d+ )?best\b.{0,40}\b(?:books|tools|apps|gifts|laptops|phones|picks)|how to\b|step-by-step|"
                     r"\bin \d+ steps|review insights|pricing, and|stocks? to buy|stock price|shares (?:rise|fall|jump|drop)|falls \d+%)", re.I)
PATCH_RE = re.compile(r"\bv?\d+\.\d+\.(?:[1-9]\d*)\b")
CJK_RE = re.compile(r"[\u3000-\u9fff\uac00-\ud7af\uff00-\uffef]")


def first_sentences(text, limit=280):
    t = re.sub(r"^\s*(?:Reported by [^.]+\.|[\d,]+ points, [\d,]+ comments on Hacker News(?: \(Show HN\))?\.)\s*", "",
               text or "").strip()
    if len(t) <= limit:
        return t
    cut = t[:limit]
    end = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
    return cut[: end + 1] if end > 80 else cut.rsplit(" ", 1)[0] + "…"


NAMED_VERSION_RE = re.compile(r"\b(?!Top\b|Series\b|Round\b|Gen\b|Phase\b|Section\b|Day\b|Part\b)[A-Z][A-Za-z]+(?:[ -][A-Z][a-z]+)?"
                              r"[ -]v?(?!(?:19|20)\d\d\b)\d+(?:\.\d+)*\b")


def raw_section(c):
    text = f"{c['title']} {c['text'][:300]}"
    if NAMED_VERSION_RE.search(c["title"]) and c.get("hint") not in ("uses", "research", "robotics") \
            and not re.search(r"\b(?:raises?|funding|lawsuit|sues|acquir)", c["title"], re.I):
        return "models"  # 'GPT-Live-1.2', 'Mistral 5 Nano and Flash': a named model with its version
    hint = c.get("hint") or ""
    if hint in ("models", "research", "robotics", "people", "uses", "opensource") and c["source"] not in ("Hacker News",) \
            and "Google News" not in c["source"]:
        if hint == "models" and not SECTION_RULES[1][1].search(text) and "Hugging Face" not in c["source"] \
                and "LMArena" not in c["source"] and "Artificial Analysis" not in c["source"]:
            hint = ""  # a lab's blog posts are not all model launches: decide from the words
        else:
            return hint
    for sec, rx in SECTION_RULES:
        if rx.search(text):
            return sec
    return hint or "industry"


RAW_SKIP_SOURCES = ("YouTube", "X via", "Product Hunt", "Bluesky", "Hugging Face Spaces")  # wait for the model's run
RAW_GATED = ("Hacker News", "Show HN", "Hugging Face papers", "Hugging Face", "GitHub", "LMArena", "Artificial Analysis")


def add_raw_stories(found, items, seen, cfg):
    """New stories straight from the sources, between the model's runs, with no model call: the source's own
    headline and opening lines, and a section from the source and the headline's words.
    A story gets in on evidence, not judgement: it comes from a hand-picked source in config/sources.json, from the
    maker's own site or a major newsroom, or from a source that only lists what crossed a bar (Hacker News points,
    Hugging Face upvotes, GitHub stars, a leaderboard); anything else needs three outlets reporting the same event.
    Reports of one event become one story, and the others its coverage ('more'), which raises its rank; a report of a
    story already on the site becomes coverage of that story. The next model run rewrites raw stories (marked 'raw')
    and removes the ones it would not have kept."""
    curated = {f["name"] for f in cfg.get("feeds", [])}
    by_url = {norm_url(i["u"]): i for i in items}
    for i in items:
        for m in i.get("more") or []:
            by_url.setdefault(norm_url(m["u"]), i)

    def attach(item, c):
        sig = text_signals(c["text"])
        if sig:
            have = item.setdefault("sig", {})
            for k, v in sig.items():
                have[k] = max(have.get(k, 0), v)
        if c.get("hn") and not item.get("hn"):
            item["hn"] = c["hn"]
        more = item.setdefault("more", [])
        src = re.sub(r" \(via Google News\)$", "", c["source"])
        if c["url"] != item["u"] and not any(norm_url(m["u"]) == norm_url(c["url"]) for m in more) and len(more) < 12:
            more.append({"src": src, "u": c["url"]})
            by_url[norm_url(c["url"])] = item
            return 1
        return 0

    covered, clusters = 0, []
    for c in sorted(found, key=lambda c: c["date"]):
        c["id"] = item_id(c["url"])
        title = c["title"]
        if c["id"] in seen or norm_url(c["url"]) in by_url or c["source"].startswith(RAW_SKIP_SOURCES):
            continue
        if CJK_RE.search(title) or JUNK_RE.search(title) or not about_ai(title + " " + c["text"][:400], c["url"]):
            continue  # stories in Chinese wait for the model, which writes them up in English
        if c["source"].startswith("GitHub ·"):
            continue  # a project's release notes: the model run picks the notable ones
        c["_w"], mn = title_words(title), c.get("mn") or ""
        twin = next((i for i in items if same_story(c["_w"], mn, i)), None)
        if twin:
            covered += attach(twin, c)
            continue
        group = next((g for g in clusters if same_story(c["_w"], mn, {"t": g[0]["title"], "_w": g[0]["_w"], "mn": g[0].get("mn")})), None)
        if group is not None:
            group.append(c)
        else:
            clusters.append([c])

    def strength(c):
        tier = source_tier({"u": c["url"], "src": c["source"]})
        return (tier, c["source"] in curated, c["source"].startswith(RAW_GATED), "Google News" not in c["source"])

    added, gn = [], 0
    for g in clusters:
        outlets = {re.sub(r" \(via Google News\)$", "", c["source"]) for c in g}
        best = max(g, key=lambda c: (strength(c), -c["date"].timestamp()))
        st = strength(best)
        if not (st[0] or st[1] or st[2] or len(outlets) >= 3):
            continue
        if "news.google.com" in best["url"]:
            if gn >= 40:
                continue
            gn += 1
            real = decode_google_news(best["url"])
            if not real or norm_url(real) in by_url or item_id(real) in seen:
                continue
            best["url"], best["id"] = real, item_id(real)
        c = best
        sec = raw_section(c)
        item = {"id": c["id"], "t": c["title"][:140], "s": first_sentences(c["text"]), "src": c["source"], "u": c["url"],
                "d": min(x["date"] for x in g).isoformat(timespec="minutes"), "c": sec, "imp": 2,
                "a": NOW.isoformat(timespec="minutes"), "raw": 1}
        for k_in, k_out in (("author", "au"), ("yt", "yt"), ("hn", "hn"), ("img", "img"), ("tw", "tw"), ("link", "lk")):
            if c.get(k_in):
                item[k_out] = c[k_in]
        if not item.get("img"):
            item["img"] = next((x["img"] for x in g if x.get("img")), None) or item.pop("img", None)
            if not item["img"]:
                item.pop("img")
        if sec == "models":
            if c.get("mn"):
                item["mn"] = c["mn"]
            item["mo"] = c.get("mo") or next(m for m, rx in MODALITY_RULES if re.search(rx, c["title"], re.I))
        sig = {}
        for x in g:
            for k, v in text_signals(x["text"]).items():
                sig[k] = max(sig.get(k, 0), v)
        if sig:
            item["sig"] = sig
        item["_w"] = c["_w"]
        for x in g:
            if x is not c:
                attach(item, x)
        items.insert(0, item)
        by_url[norm_url(c["url"])] = item
        added.append(item)
    log(f"Added {len(added)} new stories without a model (from {len(clusters)} events); "
        f"{covered} reports added as coverage of stories on the site")
    return added


def fresh_run(cfg, state, feed, seen):
    """Mode 'fresh' (every two hours, free): new stories, Reddit and X posts, and every story's rank."""
    found = collect(cfg, state, NOW - timedelta(days=2))
    log(f"Read {len(status)} sources, {len(found)} stories ({elapsed()})")
    items = feed.get("items", [])
    add_raw_stories(found, items, seen, cfg)
    for job, name in ((reddit_found, "Reddit"), (x_found, "X")):
        if name == "X" and NOW.hour % 6 >= 2 and os.environ.get("X_EVERY_RUN") != "1":
            continue  # X is asked every six hours, so its guest access is not worn out
        try:
            job()
        except Exception as e:  # the news must still be saved
            log(f"{name} finder failed: {type(e).__name__}: {e}")
    cut = (NOW - timedelta(days=KEEP_DAYS)).isoformat()
    items = [i for i in items if i["d"] >= cut]
    rank_items(items, state)
    items.sort(key=lambda i: i["d"], reverse=True)
    feed["items"] = items[:MAX_ITEMS]
    voices_safely(feed)
    frontier_safely(feed, state)
    if os.environ.get("WRITE_UP_NEXT") == "1":  # the same job writes the stories up after publishing this
        state["write_up_tried"] = NOW.isoformat(timespec="minutes")
    events_safely(feed, state)
    feed["generated"] = NOW.isoformat(timespec="minutes")
    feed["sources"] = dict(sorted({**(feed.get("sources") or {}), **status}.items()))
    feed["rank"] = {"v": RANK_VERSION, "half_life_h": RANK_HALF_LIFE_H}
    if state.get("boards"):
        feed["frontier"] = frontier_of(state)
        feed["boards"] = board_list(state)
    FEED.write_text(json.dumps(feed, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    STATE.write_text(json.dumps(state, indent=0), encoding="utf-8")
    log(f"{len(feed['items'])} stories on the site ({elapsed()})")


def main():
    if MODE in ("normal", "notes"):
        check_model()
    log(f"Mode: {MODE}")
    cfg = load(CONFIG, {})
    state = load(STATE, {"seen": {}, "yt": {}})
    feed = load(FEED, {"items": []})
    seen = state.setdefault("seen", {})

    if MODE == "probe":  # free check of the output searches for one model name
        name = os.environ.get("PROBE") or "Seedance 2.6"
        w = search_words(name)
        b = bsky_output(name, w)
        log(f"Bluesky: {status.get('Bluesky search (for model output)')}; {len(b or [])} posts with media")
        y = youtube_search(name + " showcase", w)
        log(f"YouTube: {len(y or [])} results")
        cfg_ = load(CONFIG, {})
        since_ = NOW - timedelta(days=WINDOW_DAYS)
        bs_ = bluesky_search(cfg_.get("bluesky_search", {}), since_)
        log(f"Bluesky search: {len(bs_)} posts; top: {[c['title'][:50] for c in bs_[:3]]}")
        for u_ in ("https://news.smol.ai/", "https://news.smol.ai/issues"):
            r_ = get(u_, "probe")
            hrefs = sorted(set(re.findall(r'(?:issues|news)/2?6-1[12]-\d\d[\w-]*', r_.text if r_ is not None else "")), reverse=True)
            log(f"  {u_}: {getattr(r_, 'status_code', '?')}, issue links: {hrefs[:4]}")
        r_ = get("https://tldr.tech/ai/" + NOW.strftime("%Y-%m-%d"), "probe")
        log(f"  TLDR page: {getattr(r_, 'status_code', '?')}, X links: {len(TWEET_RE.findall(r_.text)) if r_ is not None else 0}")
        for f_ in [f for f in cfg_.get("feeds", []) if f.get("x_links") or f["name"] in ("Latent Space", "Import AI", "Interconnects")]:
            r_ = get(f_["url"], f_["name"])
            ents = feedparser.parse(r_.content).entries if r_ is not None else []
            for e_ in ents[:3]:
                body_ = (e_.get("content") or [{}])[0].get("value") or e_.get("summary") or ""
                log(f"  {f_['name']} entry {e_.get('published', '?')}: {len(body_)} chars, "
                    f"{len(TWEET_RE.findall(body_))} X links, {e_.get('link', '')[:60]}")
            got = from_feed(f_, since_)
            log(f"{f_['name']}: {status.get(f_['name'])}; X posts: {sum(1 for c in got if c.get('tw'))}")
        for n_ in (os.environ.get("PROBE_CIVITAI") or "Flux.2,HiDream,Wan 2.5,Qwen Image").split(","):
            c = civitai_output({"mn": n_})
            log(f"Civitai {n_}: {status.get('Civitai (for model output)')}; {len(c or [])} safe items; "
                f"{[x['u'][-50:] for x in (c or [])[:2]]}")
        return

    if MODE == "url_probe":  # check candidate source addresses from GitHub's network (saves nothing)
        for url in [u.strip() for u in (os.environ.get("PROBE") or "").split("|") if u.strip()]:
            try:
                r = HTTP.get(url, timeout=25, cookies={"CONSENT": "YES+1"})
            except requests.RequestException as e:
                log(f"{url}: {type(e).__name__}")
                continue
            ents = feedparser.parse(r.content).entries if r.ok else []
            cid = re.search(r'"externalId":"(UC[\w-]{22})"', r.text) if "youtube.com/@" in url else None
            newest = max((e.get("published") or e.get("updated") or "" for e in ents), default="")
            log(f"{url}: HTTP {r.status_code}, {r.headers.get('content-type', '')[:30]}, {len(r.content)} bytes, "
                f"{len(ents)} entries{', newest ' + newest[:25] if ents else ''}"
                f"{', channel ' + cid.group(1) if cid else ''}; titles: {[e.get('title', '')[:50] for e in ents[:3]]}")
            posts_ = list(dict.fromkeys(re.findall(r"reddit\.com/r/(\w+)/comments/(\w+)", r.text)))
            if posts_:  # links to Reddit posts on the page, by subreddit
                from collections import Counter
                log(f"    {len(posts_)} Reddit post links; subreddits {Counter(s_ for s_, _ in posts_).most_common(12)}")
            if "bing.com/search" in url:  # search results: show what each one says
                for e in ents[:12]:
                    log(f"    {e.get('published', '')[:16]} | {e.get('title', '')[:90]} | {e.get('link', '')[:110]} | "
                        f"{text_of(e.get('summary') or '', 200)}")
            if r.ok and "html" in r.headers.get("content-type", "") and not ents:
                info = page_info(url, render=True)  # what a release search would read, with the browser if needed
                log(f"  page text {visible_text_len(r.text)} chars as sent, {len((info or {}).get('text', ''))} read; "
                    f"media {[m['t'] + ' ' + m['u'][-40:] for m in (info or {}).get('media', [])[:5]]}; browser {BROWSER}")
        return

    if MODE == "voices":  # only rebuild voices.json from the saved feed (free)
        build_voices(feed)
        return
    if MODE == "frontier":  # only rebuild frontier.json from the saved feed (free)
        frontier_safely(feed, state)
        STATE.write_text(json.dumps(state, indent=0), encoding="utf-8")
        log(f"Frontier done ({elapsed()})")
        return
    if MODE == "events":  # only rebuild today.json from the saved files
        events_safely(feed, state)
        STATE.write_text(json.dumps(state, indent=0), encoding="utf-8")
        return
    if MODE == "fresh":  # new stories, Reddit and X posts and every story's rank (free: no AI model calls)
        fresh_run(cfg, state, feed, seen)
        return
    if MODE in ("reddit", "x", "daily"):  # only refresh Reddit and/or X posts (free: no AI model calls)
        if MODE in ("reddit", "daily"):
            reddit_found()
        if MODE in ("x", "daily"):
            x_found()
        return
    if MODE == "release_probe":  # show what the release-details search sees for some models (saves nothing)
        try:
            r = HTTP.get(f"{API_BASE}/models", headers={"Authorization": f"Bearer {API_KEY}"}, timeout=30)
            log("Models offered: " + json.dumps(r.json().get("data", []))[:6000])
        except (requests.RequestException, ValueError) as e:
            log(f"Model list failed: {e}")
        for name in (os.environ.get("PROBE") or "Qwen4-35B-A3B").split(","):
            name = name.strip()
            item = next((i for i in feed["items"] if i.get("mn") == name), None) or {"mn": name, "u": "", "imp": 5, "t": name}
            words = search_words(name)
            r = HTTP.get("https://huggingface.co/api/models", timeout=20,
                         params={"search": words[0], "sort": "likes", "direction": -1, "limit": 60})
            ids = [x.get("id") for x in (r.json() if r.ok else [])]
            log(f"== {name}: HF search {r.status_code}, {len(ids)} ids; matching: "
                f"{[i for i in ids if i and app_matches(i, words)][:8]}")
            card = hf_model_card(item)
            if not card:
                log("  no card")
                continue
            t = card["text"]
            hits = [(m.start(), m.group(0)) for m in SCORE_RE.finditer(t)]
            log(f"  card {card['url']}: {len(t)} chars, {len(hits)} score words, first at {[h[0] for h in hits[:8]]}, "
                f"tables at {[m.start() for m in TABLE_ROW_RE.finditer(t)][:5]}, media {card['media'][:6]}")
            r2 = HTTP.get(card["url"] + "/raw/main/README.md", timeout=20)
            raw = r2.text
            log(f"  raw README {r2.status_code}: {len(raw)} chars; <table> at {[m.start() for m in re.finditer('<table', raw)][:5]}; "
                f"pipe rows {len(TABLE_ROW_RE.findall(raw))}; images {IMG_SRC_RE.findall(raw)[:10]}")
            i0 = hits[0][0] if hits else 0
            log("  text around the first score words: " + t[max(0, i0 - 300): i0 + 1500].replace("\n", " / "))
            ex = score_excerpt([card], name)
            log(f"  excerpt sent to the model: {len(ex)} chars: {ex[:800]!r}")
            try:
                bench, facts = benchmarks(ex)
                log(f"  benchmarks: {bench}; facts: {facts}")
            except (RuntimeError, ValueError) as e:
                log(f"  benchmarks failed: {e}")
        return

    if MODE == "images":
        need = [i for i in feed["items"] if not i.get("img") and not i.get("yt")
                and not any(h in i["u"] for h in NO_PAGE)]

        def add_img(i):
            info = page_info(i["u"])
            if info and info["img"]:
                i["img"] = info["img"]
            if info and info["yt"] and not i.get("yt"):
                i["yt"] = info["yt"]
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(add_img, need))
        FEED.write_text(json.dumps(feed, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        log(f"Added preview images to {sum(1 for i in need if i.get('img'))} of {len(need)} stories ({elapsed()})")
        return

    if MODE == "notes":
        status.update(feed.get("sources") or {})
        found = []
        if "leaderboards" in cfg:
            leaderboards(cfg["leaderboards"], state)  # fills state["boards"]; entries are announced on normal runs
    elif MODE == "apply":
        found = load(PENDING, [])
        for c in found:
            c["date"] = parse_time(c["date"]) or NOW
        status.update(feed.get("sources") or {})
    else:
        found = collect(cfg, state, NOW - timedelta(days=WINDOW_DAYS))
        log(f"Read {len(status)} sources ({elapsed()})")
    # stories added between runs without a model are reviewed and written up now, like any new story
    raw_ids = {i["id"] for i in feed["items"] if i.get("raw")}
    if MODE == "normal":
        found += [cand(i["u"], i["t"], i.get("s", ""), i["src"], i["c"], parse_time(i["d"]) or NOW,
                       **{k: i[k] for k in ("yt", "hn", "img", "tw") if i.get(k)}) for i in feed["items"] if i.get("raw")]

    have = {i["id"] for i in feed["items"] if not (MODE == "normal" and i.get("raw"))}
    fresh, ids = [], set()
    for c in sorted(found, key=lambda c: c["date"], reverse=True):
        c["id"] = item_id(c["url"])
        if c["id"] in seen or c["id"] in have or c["id"] in ids:
            continue
        ids.add(c["id"])
        fresh.append(c)
    # the model sees the most important candidates first (by the same signals the site ranks by), so a run that
    # runs out of calls leaves only the least important ones for later; they are on the site already as raw stories
    raw_att = {i["id"]: i.get("att", 0) for i in feed["items"] if i.get("raw")}
    fresh.sort(key=lambda c: -(raw_att.get(c["id"]) or attention({**text_signals(c["text"]),
                                                                    "tier": source_tier({"u": c["url"], "src": c["source"]})})))
    fresh = fresh[:MAX_CANDIDATES]
    log(f"{len(found)} stories found, {len(fresh)} new to review")

    if MODE == "collect":
        PENDING.parent.mkdir(parents=True, exist_ok=True)
        PENDING.write_text(json.dumps([{**c, "date": c["date"].isoformat()} for c in fresh],
                                      ensure_ascii=False, indent=1), encoding="utf-8")
        feed["sources"] = dict(sorted(status.items()))
        FEED.write_text(json.dumps(feed, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        STATE.write_text(json.dumps(state, indent=0), encoding="utf-8")
        log(f"Saved {len(fresh)} stories to {PENDING.name} for review")
        return

    # Ask the model about several batches at once; stop starting new ones when time runs
    # short, so the run always saves what it has. Unreviewed stories wait for the next run.
    batches = [fresh[n: n + BATCH] for n in range(0, len(fresh), BATCH)]
    kept, done, give_up, rejected = [], 0, [], set()
    given = load(VERDICTS, {}) if MODE == "apply" else {}

    def review(batch):
        if MODE == "apply":
            return batch, {c["id"]: given[c["id"]] for c in batch if c["id"] in given}, None
        if give_up:
            return batch, None, "skipped: the model is refusing requests, left for the next run"
        if time.monotonic() - START > TIME_BUDGET:
            return batch, None, "skipped: out of time, left for the next run"
        try:
            try:
                return batch, sort_batch(batch), None
            except ValueError as e:  # the reply was not valid JSON: ask again, in two smaller halves
                log(f"  a batch reply was not valid JSON ({str(e)[:60]}); asking again in two halves")
                half = len(batch) // 2 or 1
                verdicts = {}
                for part in (batch[:half], batch[half:]):
                    if part:
                        verdicts.update(sort_batch(part))
                return batch, verdicts, None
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
                else:
                    rejected.add(c["id"])
            log(f"  batch {done}/{len(batches)} reviewed; {len(kept)} kept so far ({elapsed()})")

    if MODE == "normal":
        state["written_up"] = NOW.isoformat(timespec="minutes")  # scripts/plan_run.py: the next one is due hours later
        recent_cut = (NOW - timedelta(days=WINDOW_DAYS)).isoformat()
        kept = drop_duplicates(kept, [i for i in feed["items"] if i["d"] >= recent_cut and not i.get("raw")][:150])

    def build(cv):
        c, v = cv
        sec = v["section"]
        name = str(v.get("model_name") or "").strip()[:60]
        item = {
            "id": c["id"], "t": str(v.get("title") or c["title"])[:140], "s": str(v.get("summary") or "")[:500],
            "src": c["source"], "u": c["url"], "d": c["date"].isoformat(timespec="minutes"),
            "c": sec, "imp": max(1, min(5, int(v.get("importance") or 2))), "a": NOW.isoformat(timespec="minutes"),
        }
        sig = text_signals(c["text"])
        if sig:
            item["sig"] = sig
        for k_in, k_out in (("author", "au"), ("quote", "q"), ("yt", "yt"), ("hn", "hn"), ("img", "img"), ("tw", "tw"),
                            ("link", "lk")):
            if c.get(k_in):
                item[k_out] = c[k_in]
        if c.get("talk") and sec in ("models", "uses"):
            item.pop("yt", None)  # someone talking about it; the card shows real output instead
        if sec == "models" and (name or c.get("mn")):
            item["mn"] = name or c["mn"]
        mod = v.get("modality") or c.get("mo")
        if sec == "models" and mod in MODALITIES:
            item["mo"] = mod
        return item

    def showcase(item, info):
        own = official(item["u"], item)  # a news article's pictures are its own (staff, stock): keep only its videos
        gal = [m for m in (info or {}).get("media", []) if m["u"] not in (item.get("yt"), item.get("img"))
               and (m["t"] != "img" or own)]
        words = search_words(item.get("mn") or "")
        if info and words and not [m for m in gal if m["t"] != "img"]:
            # news articles often only link to the launch: follow links that name the model
            for href, label in info.get("links", []):
                y = YT_RE.search(href)
                if y and words[0] in (href + " " + label).lower().replace("-", " ") and {"t": "yt", "u": y.group(1)} not in gal:
                    gal.append({"t": "yt", "u": y.group(1)})
            for href in naming_links(info.get("links"), words, 2):
                sub = page_info(href, official(href, item))
                gal += [m for m in (sub or {}).get("media", []) if m not in gal and (m["t"] != "img" or official(href, item))]
        gal = tidy_gal(gal)
        if gal:
            item["gal"] = gal

    def wants_page(cv):
        c, v = cv
        if any(h in c["url"] for h in NO_PAGE) and "news.google.com" not in c["url"]:
            return False
        return v["section"] in ("models", "robotics", "uses") or v.get("is_release") or not (c.get("img") or c.get("yt"))

    # "Built with AI" stories whose page isn't opened (Hacker News, Bluesky, YouTube) still get a write-up
    def notes_only(item):
        if item["c"] == "uses" and MODE == "normal" and "k" not in item:
            add_notes(item, next((c["text"] for c, _ in kept if c["id"] == item["id"]), ""))
        return item

    def enrich(cv):
        c, v = cv
        item = build(cv)
        if time.monotonic() - START > TIME_BUDGET + 300:
            return item
        info = open_page(item)  # Google News links are swapped for the real article first
        if info:
            if info["yt"] and not item.get("yt"):
                item["yt"] = info["yt"]
            if info["tweet"]:
                item["tw"] = info["tweet"]
            if info["img"] and not item.get("img") and not item.get("yt"):
                item["img"] = info["img"]
            if v["section"] == "models":
                showcase(item, info)
            if v["section"] == "uses" and MODE == "normal":
                add_notes(item, info["text"] if len(info["text"]) > 200 else c["text"])
            if (v.get("is_release") or v["section"] == "models") and MODE == "normal" and has_scores(info["text"]):
                try:
                    bench, facts = benchmarks(score_excerpt([{"text": info["text"], "url": item["u"]}],
                                                            item.get("mn") or item["t"]))
                    if bench:
                        item["bench"], item["bsrc"] = bench, item["u"]
                        item["bo"] = int(official(item["u"], item))
                    if facts:
                        item["facts"] = facts
                except (RuntimeError, ValueError) as e:
                    log(f"  benchmarks failed for {c['url']}: {e}")
        elif "news.google.com" in item["u"]:
            item["gnt"] = 1
        return item

    to_open = [cv for cv in kept if wants_page(cv)][:MAX_PAGE_FETCHES]
    opened = {cv[0]["id"] for cv in to_open}
    with ThreadPoolExecutor(max_workers=max(PARALLEL, 8)) as pool:
        new_items = list(pool.map(enrich, to_open))
    rest = [build(cv) for cv in kept if cv[0]["id"] not in opened]
    with ThreadPoolExecutor(max_workers=PARALLEL) as pool:
        new_items += list(pool.map(notes_only, rest))
    log(f"Opened {len(to_open)} article pages ({elapsed()})")

    if MODE in ("normal", "notes"):
        recent_models = [i for i in feed["items"] if i["c"] == "models" and (len(i.get("demos") or []) < 2 or not i.get("apps")
                                                                            or len(i.get("civ") or []) < 2)
                         and i.get("dtry", 0) < 6
                         and i["d"] >= (NOW - timedelta(days=21)).isoformat()][:40]
        unnamed = [i for i in new_items + feed["items"] if i["c"] == "models" and (not i.get("mn") or not i.get("mo"))
                   and i.get("ntry", 0) < 3][:80]
        if unnamed:
            def name_row(i):
                row = {"id": i["id"], "title": i["t"], "summary": i.get("s", "")[:300]}
                if i.get("ntry") and not any(h in i["u"] for h in NO_PAGE):  # the headline was not enough: read the story
                    info = page_info(i["u"])
                    if info:
                        row["text"] = info["text"][:1200]
                return row
            with ThreadPoolExecutor(max_workers=8) as pool:
                rows_ = list(pool.map(name_row, unnamed))
            try:
                names = parse_json(chat(NAMES_PROMPT, json.dumps(rows_,
                                                                  ensure_ascii=False), max_tokens=8000)).get("models", {})
            except (RuntimeError, ValueError) as e:
                log(f"  model names failed: {e}")
                names = {}
            for i in unnamed:
                got = names.get(i["id"])
                i["ntry"] = i.get("ntry", 0) + 1
                i.pop("named", None)
                if not isinstance(got, dict):
                    continue
                if got.get("name") and not i.get("mn"):
                    i["mn"] = str(got["name"])[:60]
                if got.get("modality") in MODALITIES and not i.get("mo"):
                    i["mo"] = got["modality"]

        def old_showcase(i):
            info = open_page(i)
            had = i.get("gal", [])
            showcase(i, info)
            if had and i.get("gal") is not had:  # keep earlier images, add what was found now
                i["gal"] = tidy_gal(had + i["gal"])
            if info and info["img"] and not i.get("img"):
                i["img"] = info["img"]
            i["gtry"] = i.get("gtry", 0) + 1
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(old_showcase, [i for i in feed["items"] if i["c"] == "models"
                                         and not any(m["t"] != "img" for m in i.get("gal", [])) and i.get("gtry", 0) < 3 and i["d"] >= (NOW - timedelta(days=21)).isoformat()][:40]))

        talkers = {f"YouTube · @{y['handle']}" for y in cfg.get("youtube", []) if y.get("talk")}
        for i in feed["items"]:
            i.pop("tests", None)  # older talking-head test videos
            if i["c"] in ("models", "uses") and i["src"] in talkers:
                i.pop("yt", None)

        def demos(i):
            try:
                find_output(i)
            except Exception as e:  # one release's search must never stop the run
                log(f"  output search failed for {i.get('mn')}: {type(e).__name__}: {e}")

        def find_output(i):
            if i.get("mn") and len(i.get("demos") or []) < 2 and i.get("dtry", 0) < 6:
                vids = demo_videos(i)
                if vids is not None:
                    old = i.get("demos") or []
                    have = {v.get("id") or v.get("bs") for v in old}
                    i["demos"] = (old + [v for v in vids if (v.get("id") or v.get("bs")) not in have
                                         and not (v.get("id") and v["id"] == i.get("yt"))])[:6]
                    i["dtry"] = i.get("dtry", 0) + 1
            if i.get("mn") and not i.get("apps"):
                apps = hf_apps(i)
                if apps is not None:
                    i["apps"] = apps
            if i.get("mn") and i.get("mo") in ("image", "video", "3d") and len(i.get("civ") or []) < 2 and i.get("ctry", 0) < 6:
                civ = civitai_output(i)
                if civ is not None:
                    i["civ"] = civ
                    i["ctry"] = i.get("ctry", 0) + 1
                    log(f"  Civitai for {i['mn']}: {len(civ)} safe images or videos")
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(demos, [i for i in new_items + recent_models if i["c"] == "models"]))
        log(f"Looked for launch media and output-only demo videos ({elapsed()})")

        backfill = [i for i in feed["items"] if i["c"] == "uses" and "k" not in i][:40]

        def fill(i):
            skip = any(h in i["u"] for h in NO_PAGE)
            info = None if skip else page_info(i["u"])
            add_notes(i, info["text"] if info and len(info["text"]) > 200 else i.get("q") or i.get("s", ""))
        with ThreadPoolExecutor(max_workers=PARALLEL) as pool:
            list(pool.map(fill, backfill))
        if backfill:
            log(f"Wrote 'how / what it shows' notes for {len(backfill)} older Built with AI stories ({elapsed()})")

    # a raw story the model wrote up keeps the coverage found for it; one the model would not keep goes
    old_by_id = {i["id"]: i for i in feed["items"]}
    for i in new_items:
        was = old_by_id.get(i["id"])
        if was and was.get("raw"):
            i["a"] = was.get("a", i["a"])
            if was.get("more"):
                i["more"] = was["more"] + [m for m in i.get("more") or [] if m not in was["more"]]
    new_ids = {i["id"] for i in new_items}
    gone = (rejected & raw_ids) if MODE == "normal" else set()
    everything = new_items + [i for i in feed["items"] if i["id"] not in new_ids and i["id"] not in gone]
    if gone:
        log(f"Removed {len(gone)} stories added without a model that the model would not keep")
    if MODE in ("normal", "notes"):
        everything = repair(everything, cfg)
    capture_charts(everything)

    frontier = frontier_of(state) if MODE in ("normal", "notes") else feed.get("frontier") or {}
    if frontier:
        for i in everything:
            if i["c"] != "models":
                continue
            badge = frontier_badge(i, frontier)
            if badge:
                i["fr"] = badge
                if badge["rank"] <= 3:
                    i["imp"] = max(i["imp"], 4)
            else:
                i.pop("fr", None)

    cut = (NOW - timedelta(days=KEEP_DAYS)).isoformat()
    items = [i for i in everything if i["d"] >= cut]
    if MODE == "normal":
        try:
            reddit_found()
        except Exception as e:  # the news must still be saved
            log(f"Reddit finder failed: {type(e).__name__}: {e}")
        try:
            x_found()
        except Exception as e:  # the news must still be saved
            log(f"X finder failed: {type(e).__name__}: {e}")
    try:
        rank_items(items, state)
    except Exception as e:  # the news must still be saved
        log(f"Ranking failed: {type(e).__name__}: {e}")
    items.sort(key=lambda i: i["d"], reverse=True)
    report = health(items[:MAX_ITEMS], status) if MODE in ("normal", "notes") else feed.get("health")
    feed = {
        "generated": feed.get("generated") if MODE == "notes" else NOW.isoformat(timespec="minutes"),
        "model": MODEL,
        "items": items[:MAX_ITEMS],
        "sources": dict(sorted(status.items())),
        "frontier": frontier,
        "boards": board_list(state) if state.get("boards") else feed.get("boards") or [],
        "rank": {"v": RANK_VERSION, "half_life_h": RANK_HALF_LIFE_H},
    }
    if MODE in ("normal", "notes"):
        voices_safely(feed)
        frontier_safely(feed, state)
        events_safely(feed, state, True)
    if report:
        feed["health"] = report
    old = int((NOW - timedelta(days=KEEP_DAYS + 10)).timestamp())
    state["seen"] = {k: t for k, t in seen.items() if t >= old}
    state["last_run"] = feed["generated"]

    prune_charts(feed["items"])
    FEED.parent.mkdir(parents=True, exist_ok=True)
    STATE.parent.mkdir(parents=True, exist_ok=True)
    FEED.write_text(json.dumps(feed, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    STATE.write_text(json.dumps(state, indent=0), encoding="utf-8")
    if MODE == "apply":
        PENDING.unlink(missing_ok=True)
        VERDICTS.unlink(missing_ok=True)
    failed = [k for k, s in status.items() if s.startswith("failed")]
    log(f"Added {len(new_items)} stories; {len(feed['items'])} on the site. "
        f"{len(status) - len(failed)} sources ok, {len(failed)} failed: {', '.join(failed) or 'none'}")
    if report and MODE in ("normal", "notes"):
        log("Site check (what is still missing; each gap is retried on the next runs):")
        for c in report["checks"]:
            log(f"  {c['n']:3d}  {c['check']}" + (f" ({c['gave_up']} given up after several tries)" if c["gave_up"] else "")
                + (f": {'; '.join(c['ex'][:4])}" if c["n"] else ""))


# ---------------------------------------------------------------- offline test helper

def fake_chat(user):
    if user.lstrip().startswith("["):
        rows = json.loads(user)
        if rows and "hint" not in rows[0] and "source" not in rows[0]:
            return json.dumps({"models": {r["id"]: {"name": "Test Model 2", "modality": "video"} for r in rows}})
        if rows and "hint" not in rows[0]:
            return json.dumps({"groups": []})
        return json.dumps({"items": [{"id": r["id"], "keep": True, "section": r["hint"] or "industry",
                                      "importance": 3, "title": r["title"][:90],
                                      "summary": "Test summary.", "is_release": r["hint"] == "models",
                                      "model_name": "Model X" if r["hint"] == "models" else "",
                                      "modality": "text" if r["hint"] == "models" else ""} for r in rows]})
    if user.startswith('{"g'):
        ids = list(json.loads(user))
        return json.dumps({"same": [ids[-2:]]})
    if '"posts"' in user:
        return json.dumps({"events": {k: {"t": "A test headline for this event", "why": "A test sentence on why this matters to readers.",
                                          "for": "", "against": v["posts"][-1]["id"]} for k, v in json.loads(user).items()}})
    if '"videos"' in user:
        return json.dumps({"keep": [v["id"] for v in json.loads(user)["videos"]][:2]})
    if '"page"' in user:
        return json.dumps({"kind": "weird", "how": "Built in a weekend with a small model.", "shows": "Test shows."})
    return json.dumps({"benchmarks": [], "facts": []})


if __name__ == "__main__":
    main()
