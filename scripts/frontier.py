"""The front page's 'Frontier models' and 'What AI is solving', written to docs/frontier.json on every run.

Frontier models: the job finds the models people are talking about by itself (new releases on the site, the top of
the public leaderboards, product names that keep coming up in the news, and the 'watch' list in config/frontier.json).
For each it searches Reddit, Hacker News, YouTube, Bluesky, X and GitHub for posts by people (not the makers, not
resellers, no ads) and sorts them into three lanes:
  made    what people built or generated with it (videos, pictures, apps, repos, games)
  limits  where it breaks: failures, tests, comparisons, complaints
  says    what people think of it
Models are ordered by how much people are engaging with them now, measured, not by an AI model.

What AI is solving: results in maths, biology, medicine, robotics and the sciences, from the stories on the site and
from searches of Hacker News, Reddit and Bluesky, ranked by attention, with what people said under them.

Nothing here needs an AI model. Every source is asked separately: one that fails leaves the saved posts in place,
and its line under 'Sources & ranking' on the site says so.
"""
import html
import json
import math
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from urllib.parse import quote

U = None  # the update_feed module, set by build()
LOCK = threading.Lock()
ARCTIC_LOCK = threading.Lock()
COUNTS = {}
# rss2json lets a free caller add only a few new feeds from reddit.com a day; a feed it has seen before is free.
# BUDGET keeps the searches to feeds it knows plus a few new ones a day, so the site's own Reddit feeds keep working.
BUDGET = {"day": "", "new": 0, "known": [], "blocked": "", "cap": 4, "skipped": 0}

LIMIT_RE = re.compile(
    r"\b(fail\w*|can'?t|cannot|couldn'?t|won'?t|struggl\w*|hallucinat\w*|wrong|broke|broken|breaks|worse|worst|nerf\w*|"
    r"refus\w*|censor\w*|limits?|limitations?|still (?:bad|can'?t|fails?)|glitch\w*|drift\w*|inconsisten\w*|bugs?|buggy|"
    r"degrad\w*|lazy|problems?|disappoint\w*|overhyped|falls? (?:apart|short)|mess(?:ed|es)? up|stress[- ]?test\w*|"
    r"tested|testing|i tried|we tried|vs\.?|versus|compar\w+|side[- ]by[- ]side|same prompt|gotchas?|weakness\w*|"
    r"mistakes?|quietly|regress\w*|safeguards?|jailbr\w*|blind test|honest|downgrade\w*|slower|expensive|rate limits?|"
    r"sycophan\w*|condescending|ignores?|forgot|loses? track|gave up|stuck)\b", re.I)
MADE_RE = re.compile(
    r"\b(made|make|built|build|building|created|creating|generated|short film|film|music video|trailer|game|app|"
    r"makes|builds|creates|generates|website|tool|workflow|one[- ]?shot\w*|vibe[- ]?cod\w*|animation|animated|series|episode|comic|prototype|project|"
    r"open[- ]?sourced?|shipped|launched my|my first|i used|using|with \w+ \d|commercial|ad spot|scene|clip|sequence|"
    r"recreated|remake|cinematic|story)\b", re.I)
# for text and code models the words have to say something was built
BUILT_RE = re.compile(r"\b(built|build(?:ing)?|builds|made (?:a|an|my|this|the|me)|created|one[- ]?shot\w*|vibe[- ]?cod\w*|"
                      r"game|app|website|prototype|open[- ]?sourced?|shipped|i made|we made|show hn)\b", re.I)
AD_RE = re.compile(
    r"(use (?:my )?code|promo ?code|coupon|discount|\b\d{1,2} ?% ?off\b|limited[- ]time|sign ?up (?:now|today|free)|"
    r"free credits|link in (?:bio|comments?|description)|affiliate|sponsored|giveaway|unlimited (?:generations|access|use)|"
    r"try (?:it )?(?:now|for free|free)|available (?:now )?(?:on|at|in) (?:our|my)|get access|join (?:the )?waitlist|"
    r"subscribe|#ad\b|black friday|cyber monday|deal\b|for free|\bfree\b.{0,40}(?:no api|no card|no key|unlimited|access)|"
    r"no api key|without paying|cheapest|\$\d+ (?:a|per) month)", re.I)
JUNK_REPO_RE = re.compile(r"api|proxy|2api|free|crack|jailbr|unlimited|keys?\b|account|register|reverse|awesome|"
                          r"leak|system[-_ ]?prompt|mirror|relay|gateway|token|cookie|bypass|nsfw", re.I)
BRANDS = {"claude", "openai", "google", "meta", "anthropic", "xai", "bytedance", "kuaishou", "alibaba", "microsoft",
          "nvidia", "deepmind", "mistral", "apple", "amazon", "tencent"}
TIER_RE = re.compile(r"\s*\((?:[^)]*)\)|[-_ ](?:20\d{6}|\d{4}-\d{2}-\d{2})\b|\b(?:preview|max|high|medium|low|xhigh|"
                     r"thinking|reasoning|latest|beta|exp|experimental|flagship|720p|1080p)\b", re.I)
ORG_PRODUCT_RE = re.compile(
    r"\b(OpenAI|Google|Anthropic|Meta|xAI|Microsoft|Apple|ByteDance|Alibaba|DeepSeek|Nvidia|Amazon|Mistral|Kling|"
    r"Runway|ElevenLabs|Suno|Midjourney|Tencent|Baidu|Perplexity|Cursor|DeepMind)(?:'s)? ((?:[A-Z][\w.-]*|\d[\w.]*)"
    r"(?: (?:[A-Z0-9][\w.-]*))?)")
NOT_PRODUCT = re.compile(r"^(CEO|CTO|Says|Said|Launches|Releases|Unveils|Brings|Adds|Opens|Plans|Wants|Is|Has|Will|"
                         r"And|Or|To|In|On|For|With|The|A|An|AI|Research|Researchers|Team|Lab|Labs|Co-founder|Chief|"
                         r"President|Board|Stock|Shares|Revenue|Deal|Lawsuit|Data|Cloud|Engineers?|Employees?|Staff|DeepMind|Research|"
                         r"Users?|Models?|New|Latest|First|Its|Their|Now|May|Could|Should|Must)\b")
ACHIEVE_RE = re.compile(
    r"\b(solv\w*|proves?|proved|proofs?|discover\w*|breakthroughs?|first(?: ever| time)?|new (?:drug|antibiotic|"
    r"materials?|algorithm|record|proteins?|enzyme|treatment)|designs?|designed|outperform\w*|beats?|record|"
    r"autonomous\w*|cures?|approved|approval|phase (?:1|2|3|i|ii|iii)\b|clinical trials?|state of the art|milestone|"
    r"achiev\w*|predicts?|predicted|found|finds|identif\w*|invent\w*|demonstrat\w*|completes?|completed|deploy\w*|"
    r"walks?|folds?|surpass\w*|matches|human[- ]level|superhuman|open problems?|conjectures?|cracks?|cracked|"
    r"broke|breaks|verif(?:y|ied|ies|ication)|formali[sz]\w*|advances? in|findings?|candidates?|mysteries|mystery)\b",
    re.I)
NOT_RESULT_RE = re.compile(r"\b(raises?|raised|funding|valuation|ipo|stock|shares|lawsuit|sues|sued|hiring|layoffs?|"
                           r"policy|regulat\w*|ban|bans|tariff\w*|acquires?|acquisition|earnings|revenue|price|pricing|"
                           r"opinion|podcast|interview|webinar|course|tutorial|job|jobs|bitcoin|plunges?|sell-?offs?|"
                           r"bills?|federal|oversight|guardrails?|playbook|medicaid|smuggling|endgame|unsafe|vp of|"
                           r"average person|benchmark\w*|\w+-?bench|show hn|open problems? with|struggles?|rumou?red|"
                           r"introducing .{0,40}our (?:best|most|new))\b", re.I)


def lg(x):
    try:
        return math.log10(1 + max(0.0, float(x or 0)))
    except (TypeError, ValueError):
        return 0.0


def tick(name, ok=True, n=0):
    with LOCK:
        c = COUNTS.setdefault(name, [0, 0, 0])
        c[0 if ok else 1] += 1
        c[2] += n


def norm_dots(s):
    return re.sub(r"[^a-z0-9.]", "", U.plain(str(s or "")))


def norm(s):
    return re.sub(r"[^a-z0-9]", "", U.plain(str(s or "")))


# ---------------------------------------------------------------- names

def clean_name(n):
    """'Claude Fable 5.2 (Max)' -> 'Claude Fable 5.2'; 'kling-4.0-20261103' -> 'Kling 4.0'."""
    n = re.split(r"\s*(?:/|,|&|\band\b|\bvs\.?)\s*", str(n or ""))[0]
    n = TIER_RE.sub("", n).strip(" -_")
    n = re.sub(r"(?i)\bkimi[ -]?(?=\d)", "Kimi K", n)  # headlines drop the K of 'Kimi K3.2'
    if re.search(r"\d.*[\s-]\d{4}$", n):  # a date code after the version: 'DeepSeek V4.1 Flash 1214'
        n = n[:-5].strip(" -")
    if n == n.lower():
        n = re.sub(r"(?<=[a-z])-(?=\d)|_", " ", n)
        n = " ".join(w[:1].upper() + w[1:] for w in n.split())
    return re.sub(r"\s+", " ", n).strip()


def key_of(n):
    """One key for every way a model's name is written: no brand word in front, no tier at the end."""
    words = U.plain(clean_name(n)).split()
    if len(words) > 2 and re.search(r"\d", " ".join(words[:-1])) and words[-1] in ("flash", "lite", "turbo"):
        words = words[:-1]  # 'DeepSeek V4.1 Flash' is followed as 'DeepSeek V4.1'
    while len(words) > 1 and words[0] in BRANDS and not re.match(r"v?\d", words[1]):
        words = words[1:]
    return "".join(words).strip(".")


# 'OpenAI model', 'Nvidia open-weight model': a description from a headline, not a name
DESCRIPTION_RE = re.compile(r"\b(?:models?|open[- ]?(?:weights?|source)|llms?|chatbots?|assistants?|tools?|robots?)$", re.I)


def is_description(n):
    return bool(DESCRIPTION_RE.search(n)) and not re.search(r"\d", n)


def version_of(k):
    m = re.search(r"\d+(?:\.\d+)*", k)
    return tuple(int(x) for x in m.group(0).split(".")) if m else ()


def family_of(k):
    return re.sub(r"\d+(?:\.\d+)*", "#", k)


# a model name that is an ordinary word plus a number ('Model 7') is only that model next to its maker's name
GENERIC_NAME_RE = re.compile(r"^(?:model|agent|version|project|system|series|mode|the)\b", re.I)
ORGS = {o.lower(): o for o in re.findall(r"[A-Za-z]{3,}", ORG_PRODUCT_RE.pattern.split(")")[0])}


def org_in(text):
    """The first AI maker a headline names, or ''."""
    mt = re.search(r"\b(" + "|".join(ORGS.values()) + r")\b", str(text or ""))
    return mt.group(1).lower() if mt else ""


def variants(m):
    """Word lists a post must contain to be about the model: its name, the name without the brand in front, and the
    other names in 'also'. A single plain word ('Skydive') also needs the maker's name or AI words nearby."""
    names = [m["n"], *m.get("also", [])]
    out = []
    for n in names:
        words = U.search_words(n)
        if not words:
            continue
        if not re.search(r"\d", " ".join(words)):  # 'Meta Muse Video 2': the version is part of the name
            words += [w for w in U.plain(n).split()[len(words):] if re.match(r"\d", w)][:1]
        out.append((words, len(words) == 1 and not re.search(r"\d", words[0])))
        if len(words) > 1 and words[0] in BRANDS:
            rest = words[1:]
            # 'Mistral Discovery' is not every 'discovery', nor 'Mistral 5 Flash' every '5 flash': such names need the
            # maker's name with them (the full name above), unless config lists the short one under 'also'
            if (len(rest) == 1 and not re.search(r"\d", rest[0])) or re.match(r"\d", rest[0]):
                continue
            out.append((rest, bool(GENERIC_NAME_RE.match(rest[0]))))
    seen, uniq = set(), []
    for w, ctx in out:
        if tuple(w) not in seen:
            seen.add(tuple(w))
            uniq.append((w, ctx))
    return uniq


def about(text, m):
    t = str(text or "")
    for words, ctx in m["_v"]:
        if U.has_words(t, words):
            if not ctx:
                return True
            org = m.get("org") or ""
            if (org and org.lower() in t.lower()) or U.AI_RE.search(t):
                return True
    return False


def queries(m):
    """Search phrases: the name, and the shortest other name with a version number."""
    qs = [clean_name(m["n"])]
    for words, ctx in m["_v"]:
        q = " ".join(words)
        if not ctx and q.lower() not in (x.lower() for x in qs) and re.search(r"\d", q):
            qs.append(q)
    if len(qs) == 1:
        for words, ctx in m["_v"][1:]:
            qs.append(" ".join(words))
            break
    return qs[:2]


# ---------------------------------------------------------------- who is talking

class Officials:
    """The makers' own accounts and channels, and resellers: their posts count as advertising."""

    def __init__(self, cfg, corporate=()):
        self.makers = {k.lower(): {norm(x) for x in v} for k, v in (cfg.get("makers") or {}).items()}
        self.brands = sorted(((U.plain(k).strip(), v.lower()) for k, v in (cfg.get("brands") or {}).items()),
                             key=lambda kv: -len(kv[0]))
        self.corporate = {norm(x) for x in corporate}  # company accounts on the From X list
        self.resellers = {norm(x) for x in cfg.get("resellers") or []}
        self.suffix = re.compile(r"(?:ai|app|hq|official|labs?|studio|devs?|team|news|global|io|inc|video|tv|"
                                 r"x|_)*$")

    def org_of(self, name):
        """The maker from the start of the model's name ('Gemini Helium' -> google), or ''."""
        low = U.plain(name).strip()
        for brand, org in self.brands:
            if low == brand or low.startswith(brand + " ") or (brand.endswith("-") and low.startswith(brand[:-1])):
                return org
        words = low.split()
        if len(words) > 1:  # 'Meta Muse Video 2': the company is named first
            for org in self.makers:
                if norm(words[0]) == org:
                    return org
        return ""

    def tokens(self, m):
        toks = set(self.makers.get((m.get("org") or "").lower(), set()))
        words = U.search_words(m["n"])
        if words and not re.search(r"\d", words[0]):
            toks.add(norm(words[0]))  # 'kling' for Kling 4.5, 'seedance' for Seedance 2.6
        return toks | self.resellers

    def is_official(self, who, m):
        h = norm(who)
        if not h:
            return False
        if h in self.corporate:
            return True
        base = self.suffix.sub("", h) or h
        toks = m["_off"]
        return h in toks or base in toks or any(h.startswith(t) and len(t) >= 4 and self.suffix.fullmatch(h[len(t):])
                                                for t in toks)

    def sells(self, text):
        """A title that names a reseller's site ('Made in higgsfield.ai') is an advert for it."""
        return any(f"{t}." in norm_dots(text) for t in self.resellers if len(t) >= 4)

    def sub_is_official(self, sub):
        s = norm(sub)
        return "official" in s or s in self.resellers


# ---------------------------------------------------------------- sources

MEDIA = ("video", "image", "audio", "3d")
GUIDE_RE = re.compile(r"\bhow (?:to|i make)\b|here.?s how|workflow|tutorial|\bguide\b|explain\w*|breakdown|prompts?\b|step by step|\bmaster it\b|"
                      r"\bis (?:here|now|insane|crazy|the best|a game)|game.?changer|dropped|launch\w*|what.?s new|introducing|changed|need to know|"
                      r"changes everything|has mastered|you can build|must try|should you|news\b|can now|presenta\b|\breviews?\b|\?\s*$", re.I)
WORK_RE = re.compile(r"\b(?:i|we) (?:made|turned|created|animated|recreated)\b|\bmade (?:with|using|in|by)\b|\bmy (?:first|new)\b|compilation|"
                     r"short film|music video|\bfilm\b|fan animation|trailer|episode|\bbattle\b|\bfights?\b|absolute cinema|showcase|\bdemos?\b", re.I)
TRIAL_RE = re.compile(r"\btest(?:s|ed|ing)?\b|\btried\b|compar\w+|same (?:prompt|\w+ story)|side[- ]by[- ]side|blind", re.I)


INTRO_RE = re.compile(r"\b(?:just|finally) (?:shipped|dropped|launched|released)|need to know|tutorial|explained|\bin \d+ min|\bis here\b|"
                      r"\breleased?\b|full course|step by step|\breviews?\b", re.I)


def media_lane(title, name, mo="video"):
    """A video about a video, picture or sound model. 'Sailor Mars vs Sailor Mercury | Kling 4.5' is a film somebody
    made, not a comparison; 'Kling 4.5 is here' and 'How to make anime' are talk, not work."""
    versus = re.search(r"\bvs\.?\b|\bversus\b", title, re.I)
    models = versus and re.search(re.escape(name) + r"\s*(?:vs|versus)\b|\b(?:vs\.?|versus)\s+(?:\w+\s+){0,2}" + re.escape(name)
                                  + r"|\b(?:vs\.?|versus)\s+(?:gpt|google|veo|kling|seedance|sora|muse|nano|gemini|wan|runway|midjourney|flux|grok)", title, re.I)
    if models or TRIAL_RE.search(title):
        return "limits"
    if GUIDE_RE.search(title):
        return "says"
    if mo == "audio" and not re.search(r"\b(?:song|cover|music|album|sings?|i (?:made|played|built)|we (?:made|built)|demos?)\b", title, re.I):
        return "limits" if LIMIT_RE.search(title) else "says"  # a voice model: most videos describe it
    if versus or WORK_RE.search(title):
        return "made"
    return "limits" if LIMIT_RE.search(title) else "says" if U.TALK_RE.search(title) else "made"


def post(src, m_or_none, lane_text, has_media, **kw):
    """One collected post, with its lane. For a text, code or vision model a picture alone is not a project (it is
    usually a screenshot), so the words have to say something was made."""
    p = {"src": src, **{k: v for k, v in kw.items() if v not in (None, "", [], {})}}
    text = f"{p.get('t', '')} {p.get('x', '')}"
    wordy = (m_or_none or {}).get("mo") in ("text", "code", "vision")
    if wordy and has_media:
        has_media = bool(BUILT_RE.search(text[:300]))
    if LIMIT_RE.search(lane_text or text):
        lane = "limits"
    elif has_media or src in ("gh",) or (BUILT_RE if wordy else MADE_RE).search(p.get("t") or ""):
        lane = "made"
    else:
        lane = "says"
    if src == "yt" and (m_or_none or {}).get("mo") in MEDIA:
        lane = media_lane(p.get("t") or "", clean_name(m_or_none["n"]), m_or_none["mo"])
        kw.pop("lane", None)
    elif src == "yt" and (kw.get("lane") or lane) == "made" and INTRO_RE.search(p.get("t") or ""):
        kw["lane"] = "says"  # "Anthropic just shipped Opus 5.6" is about the launch, not something made with it
    p["lane"] = kw.get("lane") or lane
    if kw.get("lane"):
        p["lk"] = 1  # the lane was set on purpose (a Show HN, a repo); later runs keep it
    if has_media:
        p["md"] = 1
    p["lt"] = (lane_text or "")[:400]
    return p


def recheck(p, m, offs=None):
    """A saved post goes through today's rules again, so a better rule also cleans up what was saved before."""
    text = f"{p.get('t', '')} {p.get('x', '')}"
    if p.get("src") not in ("story", "voice") and AD_RE.search(text[:600]):
        return None
    if offs and p.get("src") in ("x", "bsky", "yt", "reddit") and not p.get("pid") and offs.is_official(
            str(p.get("au") or "").split(".")[0], m):
        return None
    if p.get("src") in ("x", "bsky", "yt", "reddit", "story") and not about(text, m):
        return None  # found under a looser reading of the name
    under = re.search(r"under “(.{1,69})”$", str(p.get("by") or "")) if p.get("src") == "hnc" else None
    if under and not about(under.group(1), m) and not about(text, m):
        return None
    if p.get("src") in ("story", "voice") or p.get("lk") and p["src"] != "yt":
        return p
    q = post(p["src"], m, p.get("lt") or text, bool(p.get("md")),
             **{k: v for k, v in p.items() if k not in ("src", "lane", "md", "lt", "lk")})
    return q


def ago_time(s):
    """'3 days ago' -> a time."""
    m = re.search(r"(\d+)\s*(second|sec|s\b|minute|min|m\b|hour|hr|h\b|day|d\b|week|wk|w\b|month|mo|year|yr|y\b)",
                  str(s or ""))
    if not m:
        return None
    n = int(m.group(1))
    unit = {"s": "second", "sec": "second", "m": "minute", "min": "minute", "h": "hour", "hr": "hour", "d": "day",
            "w": "week", "wk": "week", "mo": "month", "y": "year", "yr": "year"}.get(m.group(2), m.group(2))
    secs = {"second": 1, "minute": 60, "hour": 3600, "day": 86400, "week": 604800, "month": 2629800,
            "year": 31557600}[unit]
    return U.NOW - timedelta(seconds=n * secs)


def count_text(s):
    """'1.2K views' -> 1200."""
    m = re.search(r"([\d.,]+)\s*([KMB])?", str(s or "").replace(",", ""))
    if not m:
        return 0
    try:
        v = float(m.group(1))
    except ValueError:
        return 0
    return int(v * {"K": 1e3, "M": 1e6, "B": 1e9}.get(m.group(2) or "", 1))


def iso(t):
    return t.isoformat(timespec="minutes") if t else ""


def rss2json(rss):
    day = U.NOW.date().isoformat()
    with LOCK:
        if BUDGET["day"] != day:
            BUDGET.update(day=day, new=0, blocked="")
        known = rss in BUDGET["known"]
        if BUDGET["blocked"] == day or (not known and BUDGET["new"] >= BUDGET["cap"]):
            BUDGET["skipped"] += 1
            return "skip"
        if not known:
            BUDGET["new"] += 1
    try:
        r = U.HTTP.get(U.REDDIT_RSS2JSON, params={"rss_url": rss, "count": 50}, timeout=25)
        j = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
    except Exception:
        return None
    if j.get("status") != "ok":
        if r.status_code == 429 or "limit" in str(j.get("message") or "").lower():
            with LOCK:
                BUDGET["blocked"] = day  # used up for today: stop asking, and leave the rest for the site's feeds
        return None
    with LOCK:
        if not known:
            BUDGET["known"] = (BUDGET["known"] + [rss])[-600:]
    return [i for i in j.get("items") or [] if isinstance(i, dict)]


def reddit_rows(items):
    """Posts from rss2json's copy of a Reddit search: id, subreddit, title, score, comments."""
    out = []
    for it in items:
        link = str(it.get("link") or "")
        m = re.search(r"/r/(\w+)/comments/([a-z0-9]{4,12})", link)
        if not m:
            continue
        stats = it.get("stats") if isinstance(it.get("stats"), dict) else {}
        try:
            score, nc = int(stats.get("likes") or 0), int(stats.get("comments") or 0)
        except (TypeError, ValueError):
            score, nc = 0, 0
        out.append({"sub": m.group(1), "id": m.group(2).lower(), "t": re.sub(r"\s+", " ", str(it.get("title") or "")),
                    "score": score, "nc": nc, "at": U.reddit_live_time(it.get("pubDate")),
                    "au": re.sub(r"^/?u/", "", str(it.get("author") or "")),
                    "body": U.text_of(str(it.get("content") or it.get("description") or ""), 600),
                    "thumb": str(it.get("thumbnail") or "") if str(it.get("thumbnail") or "").startswith("https://") else ""})
    return out


def reddit_for(rows, since, want, offs, m=None):
    """Full posts for Reddit search rows that pass `want`: media and text from the Arctic Shift archive."""
    rows = [r for r in rows if r["at"] and r["at"] >= since and want(r["t"])]
    if not rows:
        return []
    with ARCTIC_LOCK:
        details = U.reddit_arctic_ids([r["id"] for r in rows])
    out = []
    for r in rows:
        d = details.get(r["id"])
        full = U.reddit_post_from_data(d, r["sub"], {"n": "Reddit search"}) if d else None
        if d and not full:
            continue  # removed, adult or a pinned notice
        if offs.sub_is_official(r["sub"]) or (m and offs.is_official(r["au"], m)):
            continue
        body = (full or {}).get("text") or ""
        vid = (full or {}).get("vid") or None
        img = (full or {}).get("img") or r["thumb"]
        yt = (full or {}).get("yt") or ""
        if AD_RE.search(f"{r['t']} {body[:400]}"):
            continue
        score = max(r["score"], int((d or {}).get("score") or 0))
        out.append(dict(id="r" + r["id"], t=r["t"][:220], x=body[:500], au=r["au"], by=f"r/{r['sub']}",
                        u=f"https://www.reddit.com/r/{r['sub']}/comments/{r['id']}/", at=iso(r["at"]), e=score,
                        nc=max(r["nc"], int((d or {}).get("num_comments") or 0)), img=img, vid=vid, yt=yt,
                        gal=((full or {}).get("gal") or [])[:6], link=(full or {}).get("link") or "",
                        media=bool(vid or yt or (full or {}).get("v") or img and not body)))
    return out


def reddit_search(q, period, extra=""):
    rss = f"https://www.reddit.com/search.rss?q={quote(q)}&sort=top&t={period}&limit=50{extra}"
    items = rss2json(rss)
    if items == "skip":
        return []
    tick("Reddit search (rss2json)", items is not None, len(items or []))
    return reddit_rows(items or [])


def arctic_title(sub, word, days):
    with ARCTIC_LOCK:
        data = None
        for attempt in range(2):
            time.sleep(0.6)  # Arctic Shift asks callers to slow down
            try:
                r = U.HTTP.get(f"{U.REDDIT_ARCTIC}/search", timeout=30,
                               params={"subreddit": sub, "title": word, "after": f"{days}d", "limit": 100})
            except Exception:
                break
            if r.ok:
                data = r.json().get("data")
                break
            wait = int(r.headers.get("x-ratelimit-reset") or 0)
            if r.status_code not in (422, 429) or not 0 < wait <= 65 or attempt:
                break
            time.sleep(wait + 1)  # it says when the next minute's allowance starts
    tick("Reddit archive (Arctic Shift)", data is not None, len(data or []))
    out = []
    for d in data or []:
        if not isinstance(d, dict):
            continue
        full = U.reddit_post_from_data(d, sub, {"n": "Reddit archive"})
        if full:
            out.append((full, d))
    return out


def reddit_model(m, since, offs, cfg, days):
    rows = reddit_search(" OR ".join(f'"{q}"' for q in queries(m)), "month")
    by = {}
    for r in rows:
        if r["id"] not in by or r["score"] > by[r["id"]]["score"]:
            by[r["id"]] = r
    posts = reddit_for(list(by.values()), since, lambda t: about(t, m), offs, m)
    posts += reddit_for([r for r in by.values() if not about(r["t"], m) and about(r.get("body"), m) and r["score"] >= 50],
                        since, lambda t: True, offs, m)
    have = {p["id"] for p in posts}
    # the kind's own subreddits, from the archive (its scores lag about a day, so the live search above goes first)
    word = max(U.search_words(m["n"]) or [""], key=len)
    for sub in (cfg.get("subreddits") or {}).get(m.get("mo") or "text", [])[:4]:
        if len(word) < 4:
            break
        for full, d in arctic_title(sub, word, days):
            pid = "r" + full["id"]
            if pid in have or not about(full["t"], m) or offs.is_official(full.get("au"), m) or offs.sub_is_official(sub):
                continue
            if AD_RE.search(f"{full['t']} {(full.get('text') or '')[:400]}"):
                continue
            have.add(pid)
            posts.append(dict(id=pid, t=full["t"][:220], x=(full.get("text") or "")[:500], au=full.get("au"),
                              by=f"r/{sub}", u=full["u"], at=full["at"], e=int(full.get("score") or 0),
                              nc=int(full.get("nc") or 0), img=full.get("img"), vid=full.get("vid"), yt=full.get("yt"),
                              gal=(full.get("gal") or [])[:6], link=full.get("link"),
                              media=bool(full.get("vid") or full.get("yt") or full.get("v") or full.get("img")
                                         and not full.get("text"))))
    out = []
    for p in posts:
        media = p.pop("media")
        out.append(post("reddit", m, f"{p['t']} {p.get('x', '')[:300]}", media, **p))
    return out


def hn_search(q, since, tags="story", n=30, points=0):
    try:
        nf = f"created_at_i>{int(since.timestamp())}" + (f",points>{points}" if points else "")
        r = U.HTTP.get("https://hn.algolia.com/api/v1/search", timeout=20, params={
            "query": q, "tags": tags, "hitsPerPage": n, "numericFilters": nf})
        hits = r.json().get("hits") if r.ok else None
    except Exception:
        hits = None
    tick("Hacker News search", hits is not None, len(hits or []))
    return hits or []


def hn_comments(story_id, n=3):
    """The top comments under a Hacker News story, in Hacker News's own order (best first)."""
    try:
        r = U.HTTP.get(f"https://hacker-news.firebaseio.com/v0/item/{story_id}.json", timeout=15)
        kids = (r.json() or {}).get("kids") or [] if r.ok else []
    except Exception:
        return []
    out = []
    for kid in kids[: n + 3]:
        try:
            c = U.HTTP.get(f"https://hacker-news.firebaseio.com/v0/item/{kid}.json", timeout=15).json() or {}
        except Exception:
            continue
        if c.get("deleted") or c.get("dead") or not c.get("text"):
            continue
        text = U.text_of(c["text"], 700)
        if len(text) < 80:
            continue
        out.append({"id": kid, "au": c.get("by") or "", "x": text, "at": c.get("time")})
        if len(out) >= n:
            break
    return out


def hn_model(m, since):
    hits, seen = [], set()
    for q in queries(m):
        for h in hn_search(q, since):
            if h.get("objectID") not in seen and about(h.get("title"), m):
                seen.add(h.get("objectID"))
                hits.append(h)
    hits.sort(key=lambda h: -(h.get("points") or 0))
    out = []
    for n, h in enumerate(hits[:12]):
        pts, nc = int(h.get("points") or 0), int(h.get("num_comments") or 0)
        if pts < 3:
            continue
        sid = h["objectID"]
        url = h.get("url") or f"https://news.ycombinator.com/item?id={sid}"
        t = U.parse_time(h.get("created_at"))
        title = h.get("title") or ""
        out.append(post("hn", m, title, False, id="h" + sid, t=title[:220], au=h.get("author"), by="Hacker News",
                        u=f"https://news.ycombinator.com/item?id={sid}", link=url if h.get("url") else "",
                        at=iso(t), e=pts, nc=nc,
                        lane="made" if re.match(r"show hn", title, re.I) else None))
        if n < 4 and nc >= 8:
            for k, c in enumerate(hn_comments(sid)):
                ct = U.datetime.fromtimestamp(int(c["at"] or 0), U.UTC) if c.get("at") else t
                out.append(post("hnc", m, c["x"][:400], False, id=f"c{c['id']}", t="", x=c["x"], au=c["au"],
                                by=f"Hacker News, under “{title[:70]}”",
                                u=f"https://news.ycombinator.com/item?id={c['id']}", at=iso(ct), e=pts, k=k))
    return out


def youtube_model(m, since, offs):
    mo = m.get("mo") or "text"
    name = clean_name(m["n"])
    qs = [name, f"made with {name}"] if mo in ("video", "image", "audio", "3d") else [name, f"{name} built", f"{name} test"]
    words = m["_v"][0][0]
    found = {}
    for q in qs:
        vids = U.youtube_search(q, words)
        tick("YouTube search", vids is not None, len(vids or []))
        for v in vids or []:
            if v["id"] not in found and about(v["t"], m):
                found[v["id"]] = v
    out = []
    for v in found.values():
        if offs.is_official(v.get("ch"), m) or AD_RE.search(v["t"]) or offs.sells(v["t"]):
            continue
        at = ago_time(v.get("ago"))
        if at and at < since:
            continue
        views = count_text(v.get("views"))
        talk = bool(U.TALK_RE.search(v["t"])) or (v.get("len") or 0) > 9 * 60 and mo not in ("text", "code", "vision")
        lane = "limits" if LIMIT_RE.search(v["t"]) else "says" if talk else "made"
        if mo in ("text", "code", "vision") and lane == "made" and not BUILT_RE.search(v["t"]):
            lane = "says"
        out.append(post("yt", m, v["t"], lane == "made", id="y" + v["id"], t=v["t"], au=v.get("ch"), by="YouTube",
                        u=f"https://www.youtube.com/watch?v={v['id']}", yt=v["id"], at=iso(at or U.NOW), e=views,
                        lane=lane))
    return out


def bsky_search(q, since, n=50):
    tok = U.bsky_token()
    if not tok:
        return None
    try:
        r = U.HTTP.get("https://bsky.social/xrpc/app.bsky.feed.searchPosts", timeout=20,
                       headers={"Authorization": f"Bearer {tok}"},
                       params={"q": q, "sort": "top", "limit": n, "since": since.strftime("%Y-%m-%dT%H:%M:%SZ")})
        posts = r.json().get("posts") if r.ok else None
    except Exception:
        posts = None
    tick("Bluesky search", posts is not None, len(posts or []))
    return posts


def bsky_rows(posts):
    out = []
    for p in posts or []:
        rec = p.get("record") or {}
        text = (rec.get("text") or "").strip()
        author = p.get("author") or {}
        handle = author.get("handle", "")
        embed = p.get("embed") or {}
        media = embed.get("media") or embed
        pics = [U.clean_img(i.get("fullsize") or i.get("thumb")) for i in (media.get("images") or [])]
        pics = [x for x in pics if x][:4]
        vthumb = U.clean_img(media.get("thumbnail")) if "video" in str(media.get("$type", "")) else None
        ext = embed.get("external") or media.get("external") or {}
        out.append({"id": "b" + p.get("uri", "").rsplit("/", 1)[-1], "t": "", "x": text[:600], "au": handle,
                    "an": author.get("displayName") or handle, "by": "Bluesky",
                    "u": f"https://bsky.app/profile/{handle}/post/{p.get('uri', '').rsplit('/', 1)[-1]}",
                    "at": iso(U.parse_time(rec.get("createdAt"))), "e": p.get("likeCount", 0),
                    "img": pics[0] if pics else vthumb, "gal": pics[1:], "bvid": 1 if vthumb else None,
                    "link": ext.get("uri") if str(ext.get("uri", "")).startswith("https://") else "",
                    "media": bool(pics or vthumb)})
    return out


def bsky_model(m, since, offs):
    rows = []
    for q in queries(m)[:1]:
        posts = bsky_search(q, since)
        if posts is None:
            return []
        rows += bsky_rows(posts)
    out = []
    for r in rows:
        if not about(r["x"], m) or offs.is_official(r["au"].split(".")[0], m) or AD_RE.search(r["x"]):
            continue
        if r["e"] < 3 or len(r["x"]) < 40 and not r["media"]:
            continue
        media = r.pop("media")
        out.append(post("bsky", m, r["x"], media, **r))
    return out


def github_model(m, since):
    if (m.get("mo") or "text") not in ("text", "code", "vision", "agents"):
        return []
    out = []
    head = {"Accept": "application/vnd.github+json"}
    tok = U.os.environ.get("GITHUB_TOKEN")
    if tok:
        head["Authorization"] = f"Bearer {tok}"
    for q in queries(m)[:1]:
        try:
            r = U.HTTP.get("https://api.github.com/search/repositories", headers=head, timeout=20, params={
                "q": f'"{q}" created:>{since.date().isoformat()}', "sort": "stars", "order": "desc", "per_page": 30})
            items = r.json().get("items") if r.ok else None
        except Exception:
            items = None
        tick("GitHub search", items is not None, len(items or []))
        for x in items or []:
            stars = int(x.get("stargazers_count") or 0)
            name, desc = x.get("full_name") or "", (x.get("description") or "")[:300]
            spam = len(re.split(r"[-_]", name.split("/")[-1])) >= 7  # 'ai-trends-december-3-2026-gemini-live-…'
            if stars < 25 or spam or JUNK_REPO_RE.search(f"{name} {desc}") or not about(f"{name} {desc}", m) and not about(
                    desc, m):
                continue
            out.append(post("gh", m, desc, True, id="g" + str(x.get("id")), t=name, x=desc,
                            au=(x.get("owner") or {}).get("login"), by="GitHub", u=x.get("html_url"),
                            at=iso(U.parse_time(x.get("created_at"))), e=stars, lane="made"))
    return out


def limit_said(text, m):
    """A long post is about a model's limits only if a sentence that names the model says so."""
    return any(LIMIT_RE.search(s) and about(s, m) for s in re.split(r"(?<=[.!?])\s+|\n+", text))


def local_model(m, feed, xposts, voices, offs, since, people, rposts=()):
    """Posts already collected by the rest of the job: stories on the site, X posts, Voices takes, Reddit finds."""
    out = []
    for i in feed.get("items") or []:
        text = f"{i.get('t', '')} {i.get('mn', '')}"
        if not about(text, m) and not about(i.get("s"), m):
            continue
        if i.get("c") == "models" and key_of(i.get("mn") or "") == m["k"]:
            continue  # the launch itself is shown as the model's own link
        if (U.parse_time(i.get("d")) or U.NOW) < since:
            continue
        lane = "made" if i.get("c") == "uses" else "news"
        if LIMIT_RE.search(i.get("t") or ""):
            lane = "limits"
        out.append({"src": "story", "id": "s" + i["id"], "sid": i["id"], "t": i.get("t"), "x": (i.get("s") or "")[:400],
                    "by": i.get("src") or "", "u": i.get("u"), "at": i.get("d"), "e": float(i.get("att") or 0),
                    "img": i.get("img") if i.get("c") == "uses" else None, "lane": lane})
    for p in xposts:
        text = html.unescape(p.get("text") or p.get("t") or "")
        if not about(text, m) or AD_RE.search(text):
            continue
        h = p.get("h") or ""
        person = people.get(h.lower())
        if offs.is_official(h, m) and not person:
            continue
        maker = bool(person and offs.is_official(h, m))
        vid = p.get("vid") if isinstance(p.get("vid"), dict) else None
        out.append(post("x", m, text, bool(vid or p.get("img")), id="x" + str(p.get("id")), t="", x=text[:600],
                        au=h, an=p.get("an"), by="X", u=p.get("u"), at=p.get("at"), e=int(p.get("likes") or 0),
                        img=p.get("img"), vid=vid, av=p.get("av"), maker=1 if maker else None,
                        pid=person["id"] if person else None))
    for t in voices:
        text = f"{t.get('t', '')} {t.get('x', '')}"
        if t.get("k") == "x" or not about(text, m):
            continue  # X takes are already above
        out.append({"src": "voice", "id": "v" + t["id"], "pid": t.get("p"), "t": t.get("t") or "", "x": (t.get("x") or "")[:500],
                    "by": t.get("src") or "", "u": t.get("u"), "at": t.get("at"), "e": float(t.get("w") or 0),
                    "sid": t.get("sid"), "lane": "limits" if limit_said(text, m) else "says"})
    for p in rposts:  # the site's own Reddit posts
        text = f"{p.get('t') or ''} {(p.get('text') or '')[:300]}"
        if not about(text, m) or AD_RE.search(text) or not p.get("id") or offs.is_official(p.get("au"), m):
            continue
        body, vid = p.get("text") or "", p.get("vid") if isinstance(p.get("vid"), dict) else None
        out.append(post("reddit", m, text, bool(vid or p.get("yt") or p.get("img") and not body), id="r" + str(p["id"]),
                        t=str(p.get("t") or "")[:220], x=body[:500], au=p.get("au"), by=f"r/{p.get('sub')}", u=p.get("u"),
                        at=p.get("at"), e=0 if p.get("sc") == "activity" else int(p.get("score") or 0),
                        nc=int(p.get("nc") or 0), img=p.get("img"), vid=vid, yt=p.get("yt"), gal=(p.get("gal") or [])[:6]))
    return out


# ---------------------------------------------------------------- weights

def weight(p):
    """How much attention the post got, comparable across sites (log scale), before its age is counted."""
    s, e = p.get("src"), p.get("e") or 0
    if s == "reddit":
        w = 1.0 * lg(e) + 0.25 * lg(p.get("nc"))
    elif s == "hn":
        w = 1.1 * lg(e) + 0.3 * lg(p.get("nc"))
    elif s == "hnc":
        w = 0.8 * lg(e) - 0.15 * (p.get("k") or 0) + 0.3
    elif s == "yt":  # views come easy on YouTube, and most videos about a model are hype
        w = 0.7 * max(0.0, lg(e) - 2.2) * (0.7 if p.get("lane") == "says" else 1.0)
    elif s == "bsky":
        w = 0.9 * lg(e)
    elif s == "x":
        w = 0.75 * lg(e)
    elif s == "gh":
        w = 0.9 * lg(e)
    elif s == "story":
        w = 1.0 + 0.5 * float(e)
    elif s == "voice":
        w = 1.5 + 0.6 * float(e)
    else:
        w = lg(e)
    if p.get("pid") and s == "x":
        w += 0.8  # a person on the Voices list
    if p.get("maker"):
        w *= 0.5  # the maker's own people talk it up
    return round(max(0.0, w), 3)


def decayed(p, half_days):
    t = U.parse_time(p.get("at")) or U.NOW
    age = max(0.0, (U.NOW - t).total_seconds() / 86400)
    return p["w"] * 0.5 ** (age / half_days)


# ---------------------------------------------------------------- which models

LAUNCH_SKIP_RE = re.compile(r"^(?:show|ask|tell|launch) hn\b|\b(?:vs\.?|versus|review|benchmark|refuses|breaks?|"
                            r"is|are|was|were|why|how|what|when|should|could|would|will|has|have|my|i|we)\b", re.I)
MEDIUM_WORDS = [("video", r"video|veo|kling|seedance|sora"), ("image", r"image|imagen|banana|diffusion|seedream"),
                ("audio", r"music|voice|speech|audio|transcri\w*|tts|lyria|suno"), ("robotics", r"robot\w*"),
                ("3d", r"\b3d\b|world model"), ("code", r"cod(?:e|ing|er)|codex|agentic coding")]


def launch_name(title, url):
    """A model's name from a launch headline ('GLM-5.4: Toward generalized coding…' -> 'GLM-5.4',
    'Mistral 5 Nano and Flash' -> 'Mistral 5 Nano'), with its medium, or ('', '')."""
    head = re.split(r"\s*(?::|–|—| - |\(|,)\s*", title, maxsplit=1)[0].strip()
    ai = U.about_ai(title, url) or re.search(r"\b(?:models?|weights|\d+(?:\.\d+)?[BMT])\b", title)  # '27B': a size
    if not ai or LAUNCH_SKIP_RE.search(head):
        return "", ""
    words = []
    for w in head.split():
        if not re.match(r"[A-Z0-9Π]", w):  # the name ends at the first lowercase word
            break
        words.append(w)
    name = " ".join(words)
    named = re.search(r"\d", name) or (len(words) == 2 and words[0].lower() in ORGS)  # 'Amazon Ergo'
    if not words or len(words) > 4 or not named or not (head == name or len(head.split()) <= 6):
        return "", ""
    low = title.lower()
    mo = next((mo for mo, r in MEDIUM_WORDS if re.search(r"\b(?:" + r + r")\b", low)), "text")
    return name, mo


def candidates(feed, state, cfg):
    """The models worth following now, with what is known about each."""
    found = {}
    ignore = {key_of(n) for n in cfg.get("ignore") or []}
    now = U.NOW

    def add(n, src, **kw):
        n = clean_name(n)
        if is_description(n):
            return None
        plain = not re.search(r"\d", n) and len(n.split()) == 1
        if GENERIC_NAME_RE.match(n) or plain:  # 'Model 7', 'Ergo': named with their maker, or not followed
            org = (kw.get("org") or "").lower()
            if org in ORGS and not n.lower().startswith(org):
                n = f"{ORGS[org]} {n}"
            elif GENERIC_NAME_RE.match(n):
                return None
        k = key_of(n)
        if len(k) < 3 or k in ignore:
            return None
        c = found.setdefault(k, {"k": k, "n": n, "src": set(), "boards": []})
        c["src"].add(src)
        for f in ("org", "mo", "sid", "u", "d", "img", "yt"):
            if kw.get(f) and not c.get(f):
                c[f] = kw[f]
        if kw.get("att"):
            c["att"] = max(c.get("att") or 0, kw["att"])
        if kw.get("also"):
            c["also"] = kw["also"]
        if src == "watch":
            c["n"] = n
        elif src == "release" and "watch" not in c["src"] and not (len(c["n"]) > len(n) and c["n"].endswith(n)):
            c["n"] = n
        return c

    for w in cfg.get("watch") or []:
        if isinstance(w, dict) and w.get("n"):
            add(w["n"], "watch", org=w.get("org"), mo=w.get("mo"), also=w.get("also") or [])
    cut = (now - timedelta(days=45)).isoformat()
    for i in feed.get("items") or []:
        if i.get("c") == "models" and i.get("mn") and i.get("d", "") >= cut:
            yt = i.get("yt") or ""
            live = re.search(r"full-?duplex|real-?time (?:voice|speech|conversation)|speech-to-speech|voice (?:mode|agent)",
                             i.get("t") or "", re.I)
            add(i["mn"], "release", org=org_in(i.get("t")), mo="audio" if live else i.get("mo"), sid=i["id"],
                u=i.get("lk") or i.get("u"), d=i.get("d"),
                att=float(i.get("att") or 0), img=i.get("img"), yt=yt)
    for b in feed.get("boards") or []:
        for r in (b.get("top") or [])[:3]:
            c = add(r.get("n"), "board", org=r.get("org"), mo=b.get("mod"))
            if c is not None:
                c["boards"].append({"l": b.get("label"), "r": r.get("rank"), "site": b.get("site")})
    # product names that keep coming up in the news ('OpenAI's Skydive')
    names = {}
    pcut = (now - timedelta(days=10)).isoformat()
    for i in feed.get("items") or []:
        if i.get("d", "") < pcut:
            continue
        for mt in ORG_PRODUCT_RE.finditer(i.get("t") or ""):
            prod = mt.group(2).strip(" .,")
            if NOT_PRODUCT.match(prod) or len(prod) < 3:
                continue
            nm = f"{mt.group(1)} {prod}"
            e = names.setdefault(nm, {"org": mt.group(1).lower(), "ids": set(), "att": 0.0})
            e["ids"].add(i["id"])
            e["att"] += float(i.get("att") or 0)
    for nm, e in names.items():
        if len(e["ids"]) >= 3 and e["att"] >= 3:
            prod = nm.split(" ", 1)[1]
            add(nm, "news", org=e["org"], also=[prod] if not re.search(r"\d", prod) else [])
    for h in hn_search("", now - timedelta(days=int(cfg.get("days") or 30)), n=200, points=300):
        nm, mo = launch_name(h.get("title") or "", h.get("url") or "")
        if nm:
            add(nm, "launch", org=org_in(h.get("title")) or org_in(h.get("url")), mo=mo,
                u=h.get("url"), d=iso(U.parse_time(h.get("created_at"))), att=round(int(h.get("points") or 0) / 300, 1))
    # keep models followed lately, so one quiet day does not drop them
    for k, s in (state.get("models") or {}).items():
        if k not in found and s.get("checked") and s.get("seen", "") >= (now - timedelta(days=14)).isoformat() \
                and k not in ignore and not NOT_PRODUCT.match(str(s.get("n") or "").split(" ")[-1]):
            c = add(s.get("n") or k, "kept", org=s.get("org"), mo=s.get("mo"))
            if c is not None:
                for f in ("sid", "u", "d", "img", "yt", "also"):
                    if s.get(f) and not c.get(f):
                        c[f] = s[f]
    # merge names that are one model ('kling4.5' and 'kling4.5preview' are already one key; 'fable5.2' and
    # 'claudefable5.2' became one through key_of)
    keys = sorted(found, key=len)
    for k in keys:
        for o in keys:
            if o != k and o in found and k in found and o.startswith(k) and len(k) >= 5 and re.search(r"\d", k) \
                    and not re.search(r"\d", o[len(k):]):
                a, b = found[k], found.pop(o)
                a["src"] |= b["src"]
                a["boards"] += b["boards"]
                for f in ("org", "mo", "sid", "u", "d", "img", "yt", "att"):
                    a[f] = a.get(f) or b.get(f)
    for k in sorted(found, key=len):  # 'Meta Muse Video' (no version) joins 'Muse Video 2'
        if k in found and not re.search(r"\d", k) and "watch" not in found[k]["src"]:
            homes = [o for o in found if o != k and o.startswith(k) and re.fullmatch(r"[\d.]+\w{0,8}", o[len(k):])]
            if len(homes) == 1:
                a, b = found[homes[0]], found.pop(k)
                a["src"] |= b["src"]
                a["boards"] += b["boards"]
    # 'Claude 5.6' next to 'Claude Opus 5.6' and 'Claude Sonnet 5.6' is those two, not a third model
    for k in list(found):
        ver, brand = re.search(r"[\d.]+$", k), U.plain(found[k]["n"]).split()[0]
        if ver and k == brand + ver.group(0) and brand in BRANDS and "watch" not in found[k]["src"] and any(
                o != k and o.endswith(ver.group(0)) and U.plain(c["n"]).startswith(brand + " ")
                for o, c in found.items()):
            del found[k]
    # older versions of one family give way to the newest ('Kling 4.0' to 'Kling 4.5') unless watched
    fam = {}
    for k, c in found.items():
        fam.setdefault(family_of(k), []).append(c)
    for group in fam.values():
        if len(group) < 2:
            continue
        newest = max(group, key=lambda c: version_of(c["k"]))
        for c in group:
            if c is not newest and "watch" not in c["src"] and version_of(c["k"]) < version_of(newest["k"]):
                c["older"] = newest["n"]
    out = []
    for c in found.values():
        if c.get("older"):
            continue
        c["org"] = (c.get("org") or "").lower()
        c["mo"] = c.get("mo") or "text"
        c["src"] = sorted(c["src"])
        out.append(c)
    return out


def importance(m, posts):
    """How much people are engaging with the model now: the top posts by people (decayed by age, five days to half),
    the launch story's attention, its best leaderboard place, and a little for being new."""
    by_people = sorted((decayed(p, 5) for p in posts if not p.get("maker") and p.get("src") != "story"), reverse=True)
    talk = sum(by_people[:25])
    news = sorted((decayed(p, 5) for p in posts if p.get("src") == "story"), reverse=True)
    best = min([int(b["r"]) for b in m.get("boards") or [] if str(b.get("r", "")).isdigit()] or [99])
    board = 2.0 if best == 1 else 1.2 if best <= 3 else 0.5 if best <= 10 else 0.0
    rel = U.parse_time(m.get("d"))
    new = 2.0 * 0.5 ** (max(0.0, (U.NOW - rel).total_seconds() / 86400) / 10) if rel else 0.0
    return round(talk + 0.5 * sum(news[:6]) + 0.5 * float(m.get("att") or 0) + board + new, 3)


# ---------------------------------------------------------------- what AI is solving

AI_SCI_RE = re.compile(r"\b(alpha(?:fold|proof|evolve|geometry|genome)|gpt|claude|gemini|llms?|neural|deep learning|"
                       r"machine learning|models?|agents?|autonomous|foundation model)\b", re.I)


# a result is AI's when the post, its link or its source names an AI lab or model; titles often don't
AI_LAB_RE = re.compile(r"\b(open ?ai|anthropic|deep ?mind|google ai|google research|meta ai|xai|grok|mistral|"
                       r"deepseek|qwen|alibaba|moonshot|kimi|harmonic|aristotle|axiom math|math inc|"
                       r"futurehouse|isomorphic|periodic labs|lila sciences|sakana|nvidia research|"
                       r"alpha(?:fold|proof|evolve|geometry|genome)|copilot|codex|opus|sonnet|fable|astra|o\d|"
                       r"ai[- ](?:generated|assisted|discovered|proof|system|model|lab)|artificial intelligence)\b",
                       re.I)


def ai_evident(it, offs, names):
    """Does anything about the post say AI got this result: its words, its link, a lab's account, a model's name?"""
    text = " ".join(str(it.get(f) or "") for f in ("t", "x", "u", "link"))
    if U.AI_RE.search(text) or AI_SCI_RE.search(text) or AI_LAB_RE.search(U.plain(text) + " " + text):
        return True
    low = U.plain(text)
    if any(n in low for n in names):
        return True
    who = norm(it.get("au") or it.get("h") or "")
    return bool(who) and any(who in hs for hs in offs.makers.values())


def clip_line(text, n=160):
    """An X post's first line, as a headline."""
    line = re.sub(r"https?://\S+", "", text).strip().split("\n")[0].strip(" :")
    return line if len(line) <= n else line[:n].rsplit(" ", 1)[0] + "…"


# a paper or preprint is a result in itself, whatever its title says ('The matrix multiplication exponent is 9/4')
PAPER_RE = re.compile(r"\[pdf\]|^https?://(?:[\w-]+\.)*(?:arxiv\.org|alphaxiv\.org|openreview\.net|biorxiv\.org|"
                      r"medrxiv\.org|chemrxiv\.org|nature\.com/articles|science\.org/doi|doi\.org|pnas\.org)/|"
                      r"\.pdf(?:$|[?#])|/preprints?/", re.I)


def result_ok(text, url=""):
    if NOT_RESULT_RE.search(text) or len(re.findall(r"[a-z][A-Z]", text)) >= 4:  # 'woN't iT bE GReAt' mocks, not reports
        return False
    return bool(ACHIEVE_RE.search(text) or PAPER_RE.search(text) or (url and PAPER_RE.search(url)))


def url_words(url):
    """The words in a link's path ('github.com/openai/math/…' -> 'openai math …'), which often name the field."""
    path = re.sub(r"^https?://[^/]+", "", str(url or ""))
    return " ".join(re.findall(r"[a-z]{3,}", path.lower()))


# Anthropic's 'Claude Conjectures' are ideas in biology, not mathematical conjectures
PRODUCT_WORDS_RE = re.compile(r"\bclaude conjectures?\b(?:'s)?", re.I)


def field_of(text, fields):
    if PRODUCT_WORDS_RE.search(text):
        return field_of(PRODUCT_WORDS_RE.sub(" ", text), fields) or "bio"
    for f in fields:
        if f["_re"].search(text):
            return f["k"]
    return ""


# words that say nothing about which result it is: two posts sharing only these are different results
GENERIC = {"the", "and", "for", "with", "new", "how", "from", "that", "this", "its", "are", "has", "have", "been", "was",
           "openai", "anthropic", "google", "deepmind", "meta", "claude", "gpt", "gemini", "model", "models", "llm",
           "llms", "proof", "proofs", "proves", "proved", "prove", "solved", "solves", "solve", "conjecture",
           "conjectures", "theorem", "claims", "claim", "paper", "pdf", "using", "via", "first", "breakthrough",
           "discovers", "discovered", "discovery", "finds", "found", "shows", "result", "results", "problem", "problems",
           "open", "math", "maths", "mathematics", "research", "researchers", "says", "new", "about", "over", "into"}


def title_set(t):
    return {w for w in re.findall(r"[a-z0-9]{3,}", U.plain(t)) if w not in GENERIC}


def same_thing(it):
    """What identifies a post across sites: its Hacker News thread and its link."""
    u = re.sub(r"^https?://(www\.)?|[?#].*$|/+$", "", str(it.get("u") or "").lower())
    return {x for x in (it.get("_hn") and "hn" + str(it["_hn"]), u and "u" + u, it.get("id")) if x}


def solving(feed, state, cfg, since, offs, xposts=(), names=(), people=None):
    """Results AI got in each field, newest attention first, with what people said under them."""
    fields = []
    for f in cfg.get("fields") or []:
        try:
            fields.append({**f, "_re": re.compile(f["re"], re.I)})
        except (re.error, KeyError):
            continue
    if not fields:
        return []
    old = (state.get("solving") or {}).get("items") or {}
    found = {}

    def add(it):
        k = it.get("f") or field_of(it.get("t") or "", fields) or field_of(url_words(it.get("u")), fields)
        if not k or not result_ok(it.get("t") or "", it.get("u") or it.get("link") or ""):
            return
        it["f"] = k
        it["ai"] = bool(it.get("ai")) or ai_evident(it, offs, names)
        words, ids = title_set(it.get("t") or ""), same_thing(it)
        for o in found.values():
            if ids & o["_ids"]:  # the very same post or thread, found twice
                o["ai"] = o.get("ai") or it["ai"]
                o["_ids"] |= ids
                return
        for o in found.values():  # the same result from another site joins it
            if o["f"] == k and words and (words == o["_w"] or len(words & o["_w"]) >= max(
                    2, 0.5 * min(len(words), len(o["_w"])))):
                o["_ids"] |= ids
                o["also"] = o.get("also", []) + [{"by": it.get("by"), "u": it.get("u"), "e": it.get("e"),
                                                  "src": it.get("src")}][:6]
                o["w"] = round(o["w"] + 0.6 * it["w"], 3)
                o["ai"] = o.get("ai") or it["ai"]  # one site saying it was AI's is enough for all
                if it["w"] > o.get("_top", o["w"]) and it["src"] != "x":  # the most-engaged copy leads
                    o.update({f: it.get(f) for f in ("t", "u", "by", "au", "at", "src", "hn", "_hn") if it.get(f)})
                o["_top"] = max(o.get("_top", 0), it["w"])
                for f in ("img", "yt", "vid", "sid"):
                    o[f] = o.get(f) or it.get(f)
                return
        it["_w"], it["_ids"] = words, ids
        found[it["id"]] = it

    for i in feed.get("items") or []:
        if (U.parse_time(i.get("d")) or U.NOW) < since or i.get("c") in ("industry",) and not i.get("att"):
            continue
        hm = re.search(r"news\.ycombinator\.com/item\?id=(\d+)", str(i.get("hn") or ""))
        it = {"src": "story", "id": "s" + i["id"], "sid": i["id"], "t": i.get("t"), "x": (i.get("s") or "")[:400],
              "by": i.get("src") or "", "u": i.get("u"), "at": i.get("d"), "e": float(i.get("att") or 0),
              "img": i.get("img"), "yt": i.get("yt"), "_hn": hm.group(1) if hm else None,
              "hn": i.get("hn") if hm else None}
        it["w"] = weight(it)
        add(it)
    # searches, a few per run in turn (all within a day)
    qs = [(f["k"], q) for f in fields for q in f.get("q") or []]
    turn = int(state.get("solving", {}).get("turn") or 0)
    per = len(qs) if U.MODE == "frontier" else max(5, len(qs) // 6 + 1)
    pick = [qs[(turn + n) % len(qs)] for n in range(min(per, len(qs)))]
    fresh = {}
    # every run: the big stories of the last days, and the biggest of the whole window, whatever words they use
    hot = hn_search("", U.NOW - timedelta(days=3), n=100, points=60) + hn_search("", since, n=200, points=250)
    for k, q in [("", None)] + pick:
        for h in (hot if q is None else hn_search(q, since, n=20)):
            title = h.get("title") or ""
            pts = int(h.get("points") or 0)
            if pts < 8:
                continue
            sid = h["objectID"]
            it = {"src": "hn", "id": "h" + sid, "t": title, "au": h.get("author"), "by": "Hacker News",
                  "u": h.get("url") or f"https://news.ycombinator.com/item?id={sid}",
                  "hn": f"https://news.ycombinator.com/item?id={sid}", "at": iso(U.parse_time(h.get("created_at"))),
                  "e": pts, "nc": int(h.get("num_comments") or 0), "_hn": sid,
                  "x": html.unescape(re.sub(r"<[^>]+>", " ", h.get("story_text") or ""))[:400]}
            it["w"] = weight(it)
            fresh[it["id"]] = it
        for r in (reddit_for(reddit_search(q, "month"), since, lambda t: True, offs) if q else []):
            if r["e"] < 20:
                continue
            r["src"] = "reddit"
            r.pop("media", None)
            r["w"] = weight(r)
            fresh[r["id"]] = r
    for p in xposts:  # X: a lab announcing a result, or people with a big following sharing one
        likes = int(p.get("likes") or 0)
        text = p.get("text") or p.get("t") or ""
        if likes < 300 or not text:
            continue
        h = str(p.get("h") or "")
        it = {"src": "x", "id": "x" + str(p.get("id")), "t": clip_line(text), "x": text[:400], "au": h,
              "by": p.get("an") or h, "u": p.get("u"), "link": p.get("link") or "", "at": p.get("at"), "e": likes,
              "img": p.get("img"), "pid": (people or {}).get(h.lower(), {}).get("id")}
        it["w"] = weight(it)
        fresh[it["id"]] = it
    for it in list(old.values()) + list(fresh.values()):
        if it.get("src") == "story" or (U.parse_time(it.get("at")) or U.NOW) < since:
            continue
        it = {k: v for k, v in it.items() if k not in ("_w", "_ids", "_top", "also", "ai", "f")}  # today's rules place it again
        add(it)
    found = {k: o for k, o in found.items() if o.get("ai")}
    # what people said: the top Hacker News comments under the biggest results
    saved = {k: v.get("said") for k, v in old.items() if v.get("said")}
    tops = sorted(found.values(), key=lambda o: -decayed(o, 7))
    asked = 0
    for o in tops[:40]:
        if o["id"] in saved:
            o["said"] = saved[o["id"]]
            continue
        hid = o.get("_hn") or next((re.search(r"id=(\d+)", a.get("u") or "").group(1) for a in o.get("also", [])
                                    if a.get("src") == "hn" and re.search(r"id=(\d+)", a.get("u") or "")), None)
        if hid and asked < 8:
            asked += 1
            o["said"] = [{"au": c["au"], "x": c["x"][:500], "u": f"https://news.ycombinator.com/item?id={c['id']}"}
                         for c in hn_comments(hid, 2)]
    state["solving"] = {"turn": (turn + per) % max(1, len(qs)),
                        "items": {k: {f: v for f, v in o.items() if f not in ("_w", "_ids", "_top")} for k, o in found.items()}}
    out = []
    for f in fields:
        rows = sorted((o for o in found.values() if o["f"] == f["k"]), key=lambda o: -decayed(o, 7))[:24]
        out.append({"k": f["k"], "n": f["n"], "d": f.get("d", ""),
                    "items": [{k: v for k, v in o.items() if not k.startswith("_")} for o in rows]})
    return out


# ---------------------------------------------------------------- build

def build(u, feed, state):
    """Write docs/frontier.json. `u` is the update_feed module (its helpers and settings)."""
    global U
    U = u
    COUNTS.clear()
    BUDGET.update({k: v for k, v in (state.get("rss2json") or {}).items() if k in ("day", "new", "known", "blocked")})
    BUDGET["cap"], BUDGET["skipped"] = int(U.load(Path(U.ROOT) / "config" / "frontier.json", {}).get(
        "reddit_new_searches_per_day") or 4), 0
    root = Path(U.ROOT)
    cfg = U.load(root / "config" / "frontier.json", {})
    out_path = Path(U.os.environ.get("FRONTIER_PATH", root / "docs" / "frontier.json"))
    days = int(cfg.get("days") or 30)
    since = U.NOW - timedelta(days=days)
    xcfg = U.load(U.X_CFG, {})
    persons = {str(p.get("x") or "").lower() for p in U.load(U.PEOPLE_CFG, {}).get("people") or []}
    offs = Officials(cfg, [a for a in xcfg.get("accounts") or [] if isinstance(a, str) and a.lower() not in persons])
    people_cfg = U.load(U.PEOPLE_CFG, {})
    people = {str(p.get("x") or "").lower(): p for p in people_cfg.get("people") or [] if p.get("x")}
    xposts = [p for p in (U.load(U.X_FOUND, {}).get("posts") or []) if isinstance(p, dict)]
    rposts = [p for p in (U.load(U.REDDIT_FOUND, {}).get("posts") or []) if isinstance(p, dict)]
    voices = U.load(U.VOICES, {})
    takes = [t for t in voices.get("takes") or [] if isinstance(t, dict) and t.get("id")]
    for t in takes:  # X takes of Voices people the From X list does not follow
        if t.get("k") == "x":
            vp = next((p for p in people.values() if p["id"] == t.get("p")), None)
            xposts.append({"id": t["id"].lstrip("x"), "h": vp.get("x") if vp else "", "an": vp.get("n") if vp else "",
                           "text": t.get("x"), "u": t.get("u"), "at": t.get("at"), "likes": t.get("likes"),
                           "img": t.get("img"), "vid": t.get("vid")})
    seen_x, xs = set(), []
    for p in xposts:
        if p.get("id") not in seen_x:
            seen_x.add(p.get("id"))
            xs.append(p)

    mstate = state.setdefault("models", {})
    for k in list(mstate):  # a key made by an older rule: today's key keeps the newer record
        nk = key_of(mstate[k].get("n") or k)
        if nk != k and len(nk) >= 3:
            old = mstate.pop(k)
            if nk not in mstate or (old.get("checked") or "") > (mstate[nk].get("checked") or ""):
                mstate[nk] = old
    cands = candidates(feed, state, cfg)
    for m in cands:
        m["org"] = offs.org_of(m["n"]) or m.get("org") or ""  # the name says more than the headline
        m["_v"] = variants(m)
        m["_off"] = offs.tokens(m)
    # which to search this run: never searched first, then the longest ago (each at least every `refresh_hours`)
    stale = U.NOW - timedelta(hours=float(cfg.get("refresh_hours") or 6))
    def promise(m):  # watched, then never searched, then those that scored highest last time, then new releases by their attention
        s = mstate.get(m["k"], {})
        return ("watch" not in m["src"], bool(s.get("checked")), -(float(s.get("score") or 0) or float(m.get("att") or 0) * 3 +
                                           (2 if m.get("boards") else 0)))
    due = sorted((m for m in cands if (U.parse_time(mstate.get(m["k"], {}).get("checked")) or U.NOW - timedelta(
        days=99)) < stale), key=promise)
    if U.MODE == "frontier":  # run by hand: every model that is due, or FRONTIER_MAX of them
        due = due[: int(U.os.environ.get("FRONTIER_MAX") or 99)]
    else:
        due = due[: int(cfg.get("refresh_per_run") or 8) * (2 if U.MODE == "normal" else 1)]
    due_keys = {m["k"] for m in due}

    def search(m):
        got, okn = [], 0
        for job in (lambda: reddit_model(m, since, offs, cfg, days), lambda: hn_model(m, since),
                    lambda: youtube_model(m, since, offs), lambda: bsky_model(m, since, offs),
                    lambda: github_model(m, since)):
            try:
                got += job()
                okn += 1
            except Exception as e:  # one source failing keeps the others
                U.log(f"  frontier search failed for {m['n']}: {type(e).__name__}: {e}")
        return m["k"], got, okn

    results = {}
    if due:
        with ThreadPoolExecutor(4) as pool:
            for k, got, okn in pool.map(search, due):
                results[k] = (got, okn)
    out_models = []
    for m in cands:
        s = mstate.setdefault(m["k"], {})
        posts = {p["id"]: p for p in s.get("posts") or [] if isinstance(p, dict) and p.get("id")}
        if m["k"] in results:
            got, okn = results[m["k"]]
            for p in got:
                if p["id"] in posts:  # keep the higher count and the lane rules of today
                    p["e"] = max(float(p.get("e") or 0), float(posts[p["id"]].get("e") or 0))
                    if p.get("src") == "yt" and posts[p["id"]].get("at"):  # "1 day ago" is rounded: the first reading is the closest
                        p["at"] = min(str(p["at"]), str(posts[p["id"]]["at"]))
                posts[p["id"]] = p
            if okn:
                s["checked"] = U.NOW.isoformat(timespec="minutes")
        for p in local_model(m, feed, xs, takes, offs, since, people, rposts):
            posts[p["id"]] = p
        keep = []
        for p in posts.values():
            if (U.parse_time(p.get("at")) or U.NOW) < since:
                continue
            p = recheck(p, m, offs)
            if p is None:
                continue
            p["w"] = weight(p)
            keep.append(p)
        keep.sort(key=lambda p: -decayed(p, 7))
        s.update({"n": m["n"], "org": m.get("org"), "mo": m.get("mo"), "seen": U.NOW.isoformat(timespec="minutes"),
                  "posts": keep[:80], **{f: m[f] for f in ("sid", "u", "d", "img", "yt", "also") if m.get(f)}})
        score = importance(m, keep)
        s["score"] = score
        lanes = {"made": [], "limits": [], "says": [], "news": []}
        for p in keep:
            lanes.setdefault(p.get("lane") or "says", []).append(p)
        counts = {k: len(v) for k, v in lanes.items()}
        eng = {}
        for p in keep:
            if not p.get("maker") and p.get("src") in ("reddit", "hn", "yt", "bsky", "x", "gh"):
                eng[p["src"]] = eng.get(p["src"], 0) + int(float(p.get("e") or 0))
        top = []
        for lane, n in (("made", 14), ("limits", 10), ("says", 12), ("news", 6)):
            top += lanes.get(lane, [])[:n]
        out_models.append({"k": m["k"], "n": m["n"], "org": m.get("org") or "", "mo": m.get("mo") or "text",
                           "d": m.get("d") or "", "sid": m.get("sid") or "", "u": m.get("u") or "",
                           "img": m.get("img") or "", "yt": m.get("yt") or "", "boards": m.get("boards")[:4],
                           "why": m["src"], "score": score, "n_posts": counts, "eng": eng,
                           "checked": s.get("checked") or "",
                           # how posts write its name; 1: a plain word that needs the maker's name or 'AI' near it
                           "alt": [[" ".join(w), int(bool(ctx))] for w, ctx in m["_v"]],
                           "posts": [{k: v for k, v in p.items() if k not in ("lt", "lk", "md")} for p in top]})
    out_models.sort(key=lambda x: -x["score"])
    out_models = [x for x in out_models if sum(x["n_posts"].values()) or "watch" in x["why"]]
    cap = int(cfg.get("max_models") or 24)
    watched = [x for x in out_models[cap:] if "watch" in x["why"]]  # the models you asked to follow always show
    out_models = out_models[: max(0, cap - len(watched))] + watched \
        if watched else out_models[:cap]
    out_models.sort(key=lambda x: -x["score"])
    shown = {x["k"] for x in out_models}
    for k in list(mstate):  # forget models nobody has mentioned for three weeks
        if k not in shown and mstate[k].get("seen", "") < (U.NOW - timedelta(days=21)).isoformat():
            del mstate[k]
    try:
        names = {U.plain(m["n"]) for m in out_models if len(m["n"]) >= 5}
        fields = solving(feed, state, cfg, since, offs, xposts, names, people)
    except Exception as e:
        U.log(f"What AI is solving failed: {type(e).__name__}: {e}")
        old = U.load(out_path, {})
        fields = old.get("fields") or []
    for name, (good, bad, n) in sorted(COUNTS.items()):
        U.status[f"Frontier · {name}"] = (f"ok: {good} searches, {n} results" + (f"; {bad} failed" if bad else "")
                                          if good else f"failed: all {bad} searches")
    state["rss2json"] = {k: BUDGET[k] for k in ("day", "new", "known", "blocked")}
    if BUDGET["skipped"] or BUDGET["blocked"]:
        U.status["Frontier · Reddit search budget"] = (
            f"ok: {BUDGET['new']} new searches today" + (", used up for today" if BUDGET["blocked"] else "") +
            f"; {BUDGET['skipped']} left for later runs")
    data = {"generated": U.NOW.isoformat(timespec="minutes"), "days": days, "models": out_models, "fields": fields,
            "searched": sorted(due_keys)}
    out_path.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    U.log(f"Frontier: {len(out_models)} models ({len(due)} searched this run: "
          f"{', '.join(m['n'] for m in due[:12])}); "
          f"{sum(len(f['items']) for f in fields)} results in {len(fields)} fields")
    return data
