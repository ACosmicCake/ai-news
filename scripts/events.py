"""docs/today.json: the events that matter now, for the Today page.

A post is not an event. "OpenAI's agents pursued their own goals" is three stories, two Reddit posts and a dozen
comments, each small on its own. This script puts every story, post, video and take the other steps saved into one
pool, groups those about the same thing, and ranks the groups:

  heat    how big a post is for where it was posted: 1 is an ordinary post there, 2 is the best tenth. X posts are
          compared with that account's own posts, so a lab's routine product post does not win by follower count.
  score   heat added up over sites (each further post of one site counts less), plus outlets reporting it and
          AI leaders talking about it. Half of a post's heat is gone after HALF_H hours.
  kind    fixed weights (KIND_W): problems AI solved, projects, failures and frontier releases count more; product
          updates and small developer tools count less.

An event is shown only if it clears BAR, so a quiet day has a short page. No AI model scores or orders anything. On
write-up runs a free one says which groups are the same event, and writes one sentence on why each matters.
"""
import hashlib
import html
import json
import math
import re
import statistics
import unicodedata
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DOCS = ROOT / "docs"
OUT = DOCS / "today.json"

DAYS = 6           # posts older than this take no part
HALF_H = 36        # hours until half of a post's heat is gone
BAR = 4.2          # score an event needs to be on Today
KEEP = 26          # events saved (Today shows the ones above BAR; the rest feed "Still big" and the check)
MAX_POSTS = 14     # posts saved per event
KIND_W = {"solved": 1.5, "limits": 1.35, "made": 1.3, "release": 1.3, "says": 1.0, "news": 0.9, "product": 0.6, "tool": 0.45}
SITE_W = {"x": 1.0, "reddit": 1.0, "hn": 1.1, "yt": 0.55, "bsky": 0.6, "gh": 0.5, "hnc": 0.25, "news": 1.0, "voice": 1.0}
SITE_N = {"x": "X", "reddit": "Reddit", "hn": "Hacker News", "yt": "YouTube", "bsky": "Bluesky", "gh": "GitHub", "news": "news sites"}
# (ordinary, best tenth) reactions, used until a site has enough posts of its own to measure
NORMAL = {"x": (400, 8000), "reddit": (570, 2800), "hn": (60, 700), "yt": (17000, 136000), "bsky": (25, 240), "gh": (100, 1500), "hnc": (700, 1700)}

SAFETY = re.compile(r"\b(own goals|own[- ]set goals|self-selected goals|off[- ]script|rogue|misalign\w*|deceiv\w*|escap\w+|unsafe|jailbr\w*|"
                    r"without authori[sz]ation|halts?|paus(?:es|ed)|shut ?down|sabotag\w*|blackmail\w*|leak(?:s|ed)?)\b", re.I)
FAILS = re.compile(r"\b(fail(?:s|ed|ure)?|can.?t|cannot|won.?t|refus\w*|block(?:s|ed|ing)?|restrict\w*|hallucinat\w*|wrong|broke\w*|breaks|worse|"
                   r"worst|kills?|stopping|cancel\w*|nerf\w*|degrad\w*|downgrade\w*|struggl\w*|safeguards?|overhyped|disappoint\w*|limits?|"
                   r"data retention|regress\w*|(?:mov\w+|switch\w+) (?:\w+ ){0,4}away from)\b", re.I)
SOLVED = re.compile(r"\b(conjecture|theorem|proofs?|proved?|proves|disprove[ds]?|solved?|solves|breakthrough|discover(?:s|ed|y|ies)|cures?|"
                    r"open problem|counterexample|first[- ]ever|clinical trial)\b", re.I)
RELEASE = re.compile(r"\b(introduc\w+|announc\w+|releas\w+|launch\w*|unveil\w*|now available|is (?:here|out)|weights|meet|preview)\b", re.I)
COMMON = re.compile(r"openai|anthropic|google|deepmind|meta|mistral|deepseek|moonshot|microsoft|nvidia|claude|gemini|chatgpt|opus|sonnet|model|models|"
                    r"agents?|release[sd]?|launch(?:es|ed)?|announce[sd]?|introduc\w+|preview\w*|using|access|training|company|safety|users?|today|here|better")
NOT_LATIN = re.compile(r"[\u0400-\u04ff\u0600-\u06ff\u0900-\u097f\u0e00-\u0e7f\u3040-\u30ff\u4e00-\u9fff\uac00-\ud7af]")
ANNOUNCE = re.compile(r"\b(introducing|announcing|meet|(?:is|are) (?:here|out)|we.re (?:launching|releasing))\b", re.I)
PRODUCT = re.compile(r"\b(pricing|price|tier|plans?|subscription|app for|beta|integrat\w*|partner\w*|now (?:in|on)|rolls? out|rolling out|"
                     r"feature|upgrade|you can now|for (?:enterprise|teams|business|financial)|memories|logins?|gift|iphone|ipad|office)\b", re.I)
TOOL = re.compile(r"^(?:show hn|launch hn)\b|\b(library|sdk|cli|framework|plugin|component|wrapper|engine|open[- ]source (?:alternative|tool)|self-hosted)\b", re.I)
MADE = re.compile(r"\b(built|made (?:a|an|this|with|my)|created|one[- ]?shot\w*|game|film|movie|anim\w+|music video|scene|wrote \S+ lines|"
                  r"recreat\w*|simulat\w*|vibe[- ]?cod\w*|playable|demo)\b", re.I)
MAKERS = [("anthropic", r"anthropic|claude|\bopus\b|\bsonnet\b|\bfable\b"), ("openai", r"openai|chatgpt|\bgpt\b|gpt-|codex|skydive"),
          ("google", r"google|gemini|deepmind|\bveo\b"), ("meta", r"\bmeta\b|\bmuse\b|llama"), ("xai", r"\bxai\b|grok"),
          ("mistral", r"mistral"), ("deepseek", r"deepseek"), ("moonshot", r"moonshot|kimi"), ("alibaba", r"alibaba|qwen")]
THEMES = [("restrictions", re.compile(r"^(?=.*\b(?:refus\w*|block\w*|restrict\w*|safeguards?|guardrails?|away from|cancel\w*|limits?)\b)"
                                      r"(?=.*\b(?:research\w*|scien\w*|biolog\w*|lab|math\w*|number theory|coding tasks|hitting refusals)\b)", re.I | re.S)),
          ("agents out of control", re.compile(r"own[- ](?:set )?goals|self-selected goals|off[- ]script|rogue|eim1|own-set goals|without authori[sz]ation", re.I)),
          ("privacy", re.compile(r"data retention|retains? (?:your )?data|leak\w*|live feed of", re.I)),
          ("worse", re.compile(r"nerf\w*|degrad\w*|dumber|got worse|lobotomi\w*", re.I))]
HYPE = re.compile(r"\b(insane|all you need to know|changes everything|you won.?t believe|tutorial|how to|full course|live testing|explained|"
                  r"prompts?|vs\.?|review|breakdown|in \d+ min\w*|guide|giveaway)\b", re.I)
AI = re.compile(r"\b(ai|agi|llms?|gpt[\w.-]*|chatgpt|claude|gemini|llama|deepseek|qwen\w*|mistral|grok|openai|anthropic|deepmind|agents?|"
                r"agentic|robot\w*|humanoids?|neural|transformers?|diffusion|machine learning|inference|kimi|codex|copilot|models?|kling|"
                r"seedance|midjourney|sora|veo|superintelligence|alignment|gpus?|compute|glm[\w.-]*)\b", re.I)
STOP = set("""a an the and or of to in on for with by from at as is are was were be been its it this that these those new now how why what who when
into over after about says say said will can could would should just more most than very really not no yes you your we our they their he she his
her i my me us them there here have has had do does did get got make makes made making use uses used using like one two first all any some out up
down off so if but because also still even only much many way back been being via per vs show hn ask tell video videos live full best thing things
people today week day days year years time good great look going want need know think see try model models ai llm llms open source release released
releases releasing launch launches launched announces announced introducing introduce introduces com www https http html status watch reddit youtube twitter
""".split())


def norm(s):
    """' kling 4.5 is here ': lower case, no accents or punctuation, letters apart from digits (nrm() in docs/index.html)."""
    s = unicodedata.normalize("NFD", str(s or "")).lower()
    s = re.sub(r"[\u0300-\u036f]", "", s)
    s = re.sub(r"[^a-z0-9.]+", " ", s)
    s = re.sub(r"\bv(?=\d)", "", s)
    s = re.sub(r"([a-z])(?=\d)", r"\1 ", s)
    return " " + re.sub(r"\.(?=\s|$)", "", s).strip() + " "


def when(s):
    try:
        t = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
        return t if t.tzinfo else t.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def phrases_of(fr):
    """{model key: [' opus 5.6 ', …]}: the names that mean a model without more context."""
    out = {}
    for m in fr.get("models") or []:
        ws = {norm(w) for w, loose in m.get("alt") or [[m["n"], 0]] if not loose}
        ws |= {re.sub(r"(?<=[a-z]{3}) [a-z](?= \d)", "", w) for w in ws}  # "Kimi 3.2 Flash" is Kimi K3.2 Flash
        out[m["k"]] = sorted(ws)
    return out


def link_key(u):
    u = re.sub(r"^https?://(?:www\.)?", "", str(u or "").split("#")[0]).rstrip("/")
    if re.match(r"(?:x\.com|twitter\.com)/\w+/status/(\d+)", u):
        return "x/" + re.search(r"status/(\d+)", u).group(1)
    if re.match(r"(?:\w+\.)?reddit\.com/(?:r/\w+/)?comments/(\w+)", u):
        return "r/" + re.search(r"comments/(\w+)", u).group(1)
    if "youtube.com/watch" in u or "youtu.be/" in u:
        m = re.search(r"(?:v=|youtu\.be/)([\w-]{11})", u)
        return "y/" + m.group(1) if m else ""
    if "news.ycombinator.com/item" in u:
        m = re.search(r"id=(\d+)", u)
        return "h/" + m.group(1) if m else ""
    u = u.split("?")[0]
    if re.search(r"leaderboard|lmarena|arena\.ai", u):  # many stories cite one leaderboard page
        return ""
    return u if u.count("/") >= 1 and len(u) > 14 else ""


# ---------------------------------------------------------------- one pool of posts

def pool(feed, fr, voices, xs, rs, now):
    """{id: post}, with the ids the site uses for its post pages."""
    P, alias = {}, {}
    since = now - timedelta(days=DAYS)
    handles = {str(p.get("x") or "").lower(): p["id"] for p in voices.get("people") or []}

    def put(id_, src, t, x, at, e=0, nc=0, **kw):
        id_ = alias.get(id_, id_)
        at = when(at)
        if not at or at < since:
            return None
        p = P.get(id_)
        if p is None:
            p = P[id_] = {"id": id_, "src": src, "t": html.unescape(t or "").strip(), "x": html.unescape(x or "").strip(), "at": at, "e": 0, "nc": 0, "m": set(),
                          "lanes": {}, "links": set(), "seen_in": set(), "au": "", "pid": "", "f": "", "maker": False}
        p["e"], p["nc"] = max(p["e"], float(e or 0)), max(p["nc"], int(nc or 0))
        for k, v in kw.items():
            if k == "link":
                p["links"].add(link_key(v))
            elif v and not p.get(k):
                p[k] = v
        p["links"].discard("")
        return p

    for i in feed.get("items") or []:
        s, h = i.get("sig") or {}, link_key(i.get("hn")) or link_key(i.get("u"))
        if h.startswith("h/"):
            alias["h" + h[2:]] = "s" + i["id"]
        p = put("s" + i["id"], "news", i["t"], i.get("s"), i["d"], u=i["u"], by=i.get("src"), img=i.get("img"), yt=i.get("yt"),
                cov=max(1, s.get("cov") or 1), tier=s.get("tier"), sig=s, c=i.get("c"), imp=i.get("imp"), mn=i.get("mn"), link=i["u"], hn=h[2:] if h.startswith("h/") else "")
        if p:
            for m in i.get("more") or []:
                p["seen_in"].add(link_key(m.get("u") if isinstance(m, dict) else m))
    for q in xs.get("posts") or []:
        pid = handles.get(q["h"].lower(), "")
        put("x" + q["id"], "x", "", q.get("text") or q.get("t"), q["at"], q.get("likes"), q.get("replies"), u=q["u"], au=q["h"], an=q.get("an"),
            av=q.get("av"), pid=pid, maker=not pid, img=q.get("img") or (q.get("card") or {}).get("img"), vid=q.get("vid"), link=q.get("link"), acct=1)
    for q in rs.get("posts") or []:
        put("r" + q["id"], "reddit", q["t"], q.get("text"), q["at"], q.get("score"), q.get("nc"), u=q["u"], au=q.get("au"), by="r/" + q["sub"],
            img=q.get("img"), yt=q.get("yt"), vid=q.get("vid"), link=q.get("link"))
    for t in voices.get("takes") or []:
        if t.get("k") == "news":
            continue
        x = t.get("k") == "x"
        id_ = "s" + t["sid"] if t.get("sid") and "s" + t["sid"] in P else ("x" + str(t["id"]).lstrip("x") if x else "v" + t["id"])
        p = put(id_, "x" if x else "voice", t.get("t"), t.get("x"), t["at"], t.get("likes"), u=t["u"], pid=t["p"], img=t.get("img"), vid=t.get("vid"),
                by="" if x else t.get("src"), link=None if x else t["u"])
        if p:
            p["pid"], p["maker"] = t["p"], False
    for m in fr.get("models") or []:
        for q in m.get("posts") or []:
            if q.get("sid") and "s" + q["sid"] in P:
                p = P["s" + q["sid"]]
            else:
                src = q["src"]
                id_ = "v" + q["id"] if src == "voice" and not q["id"].startswith("v") else q["id"]
                p = put(id_, "news" if src == "story" else src, q.get("t"), q.get("x"), q["at"], 0 if src == "story" else q.get("e"), q.get("nc"), u=q.get("u"),
                        au=q.get("au"), an=q.get("an"), av=q.get("av"), pid=q.get("pid"), by=q.get("by"), img=q.get("img"), yt=q.get("yt"),
                        vid=q.get("vid"), bvid=q.get("bvid"), maker=q.get("maker"), link=q.get("link") or q.get("u"))
            if p:
                p["m"].add(m["k"])
                p["lanes"][m["k"]] = q.get("lane")
    for f in fr.get("fields") or []:
        for q in f.get("items") or []:
            id_ = "s" + q["sid"] if q.get("sid") and "s" + q["sid"] in P else q["id"]
            p = put(id_, "news" if q["src"] == "story" else q["src"], q.get("t"), q.get("x"), q["at"], 0 if q["src"] == "story" else q.get("e"),
                    q.get("nc"), u=q.get("hn") if q["src"] == "hn" else q.get("u"), au=q.get("au"), pid=q.get("pid"), by=q.get("by"), img=q.get("img"), yt=q.get("yt"), link=q.get("u"))
            if p:
                p["f"] = f["k"]
                for a in q.get("also") or []:
                    p["links"].add(link_key(a.get("u")))
    # which models a text names, by the same phrases the site links them with
    phrases = phrases_of(fr)
    for p in P.values():
        t = norm(f"{p['t']} {p.get('mn') or ''} {p['x'][:600]}")
        for k, ws in phrases.items():
            if any(w in t for w in ws):
                p["m"].add(k)
        p["text"] = f"{p['t']} {p['x'][:320]}".strip()
    return P


# ---------------------------------------------------------------- heat

def normals(P):
    """(ordinary, best tenth) reactions for each site, and the ordinary post of each X account."""
    by, acct = defaultdict(list), defaultdict(list)
    for p in P.values():
        if p["e"] > 0 and p["src"] in NORMAL:
            by[p["src"]].append(p["e"])
            if p["src"] == "x" and p["au"]:
                acct[p["au"].lower()].append(p["e"])
        hp = (p.get("sig") or {}).get("hp")
        if hp:
            by["hn"].append(hp)
    out = dict(NORMAL)
    for s, v in by.items():
        if len(v) >= 40:
            v.sort()
            med, top = v[len(v) // 2], v[int(len(v) * .9)]
            a, b = NORMAL[s]
            # half measured, half fixed: a week in which everything is big must not make big things look ordinary
            med, top = math.sqrt(max(1, med) * a), math.sqrt(max(2, top) * b)
            out[s] = (med, max(top, med * 4))
    return out, {k: statistics.median(v) for k, v in acct.items() if len(v) >= 4}


def one_heat(e, normal):
    med, top = normal
    return max(0.0, min(3.2, 1 + math.log10(max(1.0, e) / med) / math.log10(top / med)))


def news_heat(outlets, major):
    return min(3.0, 0.35 + 0.75 * math.log2(max(1.0, outlets)) + (0.5 if major else 0))


def add_heat(P, norms, acct):
    """p['h']: {site: heat}. A story carries the reactions it got elsewhere (Hacker News points, X likes, upvotes)."""
    for p in P.values():
        h = {}
        s = p.get("sig") or {}
        if p["src"] == "news":
            for k, site in (("hp", "hn"), ("rd", "reddit"), ("xl", "x")):
                if s.get(k):
                    h[site] = one_heat(s[k], norms[site])
            h["news"] = news_heat(p.get("cov") or 1, p.get("tier") == 1)
        elif p["src"] == "voice":
            h["voice"] = 1.0
        elif p["src"] in norms:
            v = one_heat(p["e"], norms[p["src"]])
            if p["src"] == "x" and p["maker"]:
                own = acct.get(p["au"].lower())
                if own:  # a lab's post counts by how far it beats that lab's ordinary post
                    v = min(v, max(0.0, 1 + math.log10(max(1.0, p["e"]) / max(20.0, own)) / 1.0))
            h[p["src"]] = v
        p["h"] = h


# ---------------------------------------------------------------- grouping

def words(p, names):
    t = norm(p["text"])
    t = re.sub(r"https? \S+", " ", t)
    for n in names:
        t = t.replace(n, " ")
    out = []
    for w in t.split():
        w = w.strip(".")
        if len(w) < 3 or w in STOP or re.fullmatch(r"[\d.]+", w):
            continue
        out.append(re.sub(r"(?:ing|ed|es|s)$", "", w) if len(w) > 5 else w)
    return out


def maker_of(p, fr_by):
    t = (p["t"] or p["x"][:260]).lower()
    hits = {org for org, rx in MAKERS if re.search(rx, t)}
    return hits.pop() if len(hits) == 1 else ""


def other_company(p, q):
    """Two headlines that open with different names, neither of which the other text mentions: "LG to deploy training
    robots" is not "Figure's 400 robots share lessons"."""
    def who(r):
        m = re.match(r"([A-Z][\w&.-]+?)(?:['’]s)?(?= )", r["t"]) if r["src"] == "news" else None
        w = m.group(1) if m else ""
        return "" if w.lower() in STOP or w.lower() in ("ai", "new", "the", "how", "why", "open", "chinese", "robot", "robots", "humanoid", "researchers", "user", "users") else w
    a, b = who(p), who(q)
    return bool(a and b and a.lower() != b.lower() and a.lower() not in q["text"].lower() and b.lower() not in p["text"].lower())


class Groups:
    def __init__(self):
        self.up = {}

    def find(self, a):
        self.up.setdefault(a, a)
        while self.up[a] != a:
            self.up[a] = self.up[self.up[a]]
            a = self.up[a]
        return a

    def join(self, a, b):
        a, b = self.find(a), self.find(b)
        if a != b:
            self.up[max(a, b)] = min(a, b)


def settle_dates(P, fr, memo):
    """When each model came out. The date in frontier.json moves with the newest story about the model, so the maker's
    own first announcement decides, and a date once found never moves later."""
    phrases, dates = phrases_of(fr), memo.setdefault("dates", {})
    for m in fr.get("models") or []:
        k = m["k"]
        said = [p["at"] for p in P.values() if p["maker"] and k in p["m"] and ANNOUNCE.search(p["t"] or p["x"][:150])
                and any(w in norm(p["t"] or p["x"][:150]) for w in phrases[k])]
        days = [d for d in (when(m.get("d")), when(dates.get(k)), min(said, default=None)) if d]
        if days:
            m["d"] = dates[k] = min(days).isoformat(timespec="minutes")
    memo["dates"] = {m["k"]: dates[m["k"]] for m in fr.get("models") or [] if m["k"] in dates}


def is_launch(p, fr_by, phrases):
    """The announcement of a model itself, not something about it: its name with a launch word, and no complaint."""
    head = p["t"] or p["x"][:150]
    if not p["m"] or not p["maker"] and (FAILS.search(head) or MADE.search(head) and p["src"] != "news"):
        return ""
    if not (RELEASE.search(head) or p.get("mn") and p.get("c") == "models"):
        return ""
    text = norm(f"{head} {p['x'][:600]}" if p["src"] == "news" and p.get("c") == "models" else head)
    for k in sorted(p["m"]):
        m, first = fr_by[k], when(fr_by[k].get("d"))
        if first and -1 <= (p["at"] - first).total_seconds() / 86400 <= 3 and any(w in text for w in phrases[k]):
            return k
    return ""


def group(P, fr, same):
    """[[post, …], …]: posts sharing a link, launches of one model, texts with the same telling words, and pairs the
    model said are one event on an earlier write-up run."""
    fr_by = {m["k"]: m for m in fr.get("models") or []}
    phrases = phrases_of(fr)
    names = sorted({w for ws in phrases.values() for w in ws}, key=len, reverse=True)
    G = Groups()
    by_link = defaultdict(list)
    own = {"x": "x/", "r": "r/", "h": "h/", "y": "y/"}
    for p in P.values():
        G.find(p["id"])
        if p["id"][0] in own:
            by_link[own[p["id"][0]] + p["id"][1:]].append(p["id"])
        for l in p["links"]:
            by_link[l].append(p["id"])
    for p in P.values():  # other reports of a story: only where that report is itself a post here
        for l in p["seen_in"]:
            if l and len(by_link.get(l, [])) == 1:
                q = P[by_link[l][0]]
                if not (p["m"] and q["m"] and not p["m"] & q["m"]) and len(set(words(p, names)) & set(words(q, names))) >= 2:
                    G.join(p["id"], q["id"])
    for l, ids in by_link.items():
        if len(set(ids)) <= 12:
            for b in ids[1:]:
                G.join(ids[0], b)
    launch = defaultdict(list)
    for p in P.values():
        k = is_launch(p, fr_by, phrases)
        p["launch"] = k
        if k:
            launch[k].append(p["id"])
    for p in P.values():  # one announcement of several models ("Opus and Sonnet 5.6") is one event
        if p["launch"]:
            for k in p["m"]:
                if k in launch and fr_by[k].get("d", "")[:10] == fr_by[p["launch"]].get("d", "")[:10] and fr_by[k].get("org") == fr_by[p["launch"]].get("org"):
                    launch[p["launch"]].append(launch[k][0])
    def family(k):  # "Kimi K3.2" and "Kimi 3.2", or Opus and Sonnet 5.6: one maker, one version number, out together
        m = fr_by[k]
        return m.get("org"), tuple(re.findall(r"\d+(?:\.\d+)*", k))
    fam = defaultdict(list)
    for k in launch:
        if family(k)[0] and family(k)[1]:
            fam[family(k)].append(k)
    for ks in fam.values():
        for b in ks[1:]:
            if abs((when(fr_by[ks[0]].get("d")) - when(fr_by[b].get("d"))).total_seconds()) < 3 * 86400:
                G.join(launch[ks[0]][0], launch[b][0])
    for p in P.values():  # "Moonshot AI launches cheaper, faster AI model" names only the maker
        if p["src"] == "news" and len(p["m"]) <= 1 and not p["launch"] and re.search(r"\b(?:launch|releas|unveil|introduc)\w*\b.*\bmodels?\b", p["t"], re.I):
            near = [] if re.search(r"\bmodels? (?:access|plans?|tiers?|subscriptions?|platforms?|apis?|marketplace)\b|\bpaid\b", p["t"], re.I) else [k for k in launch if (org := (fr_by[k].get("org") or "").lower()) and org in re.split(r"\b(?:launch|releas|unveil|introduc)", p["t"].lower())[0]
                    and abs((p["at"] - (when(fr_by[k].get("d")) or p["at"])).total_seconds()) < 1.5 * 86400]
            if near and len({family(k) for k in near}) == 1 and p["m"] <= set(near):
                p["launch"] = near[0]
                launch[near[0]].append(p["id"])
    for ids in launch.values():
        for b in ids[1:]:
            G.join(ids[0], b)

    W = {p["id"]: Counter(words(p, names)) for p in P.values()}
    df = Counter(w for c in W.values() for w in c)
    n = len(W) or 1
    V, index = {}, defaultdict(list)
    for id_, c in W.items():
        v = {w: (1 + math.log(k)) * math.log(n / df[w]) for w, k in c.items() if df[w] < n * .08}
        head = set(words({"text": P[id_]["t"]}, names))
        for w in v:
            if w in head:
                v[w] *= 1.6
        size = math.sqrt(sum(x * x for x in v.values())) or 1
        V[id_] = {w: x / size for w, x in v.items()}
        for w in V[id_]:
            if df[w] <= 60:
                index[w].append(id_)
    pairs = []
    for id_, v in V.items():
        if len(v) < 3 or P[id_]["launch"]:
            continue
        near = Counter()
        for w, x in v.items():
            if df[w] <= 60:
                for o in index[w]:
                    if o > id_:
                        near[o] += x * V[o][w]
        for o, c in near.items():
            q, p = P[o], P[id_]
            if len(V[o]) < 3 or q["launch"] or abs((p["at"] - q["at"]).total_seconds()) > 4 * 86400:
                continue
            if p["m"] and q["m"] and not p["m"] & q["m"]:
                continue
            if c < .6 and other_company(p, q):
                continue
            if c >= .34 and sum(1 for w in v if w in V[o]) >= 3:
                pairs.append((c, id_, o))
    # the closest pairs first; a group only grows by posts that are close to it on average, so chains don't run away
    members = defaultdict(set)
    for id_ in P:
        members[G.find(id_)].add(id_)

    def close(a, b):
        s = [sum(x * V[j].get(w, 0) for w, x in V[i].items()) for i in list(a)[:12] for j in list(b)[:12]]
        return sum(s) / len(s)
    for c, a, b in sorted(pairs, reverse=True):
        a, b = G.find(a), G.find(b)
        if a == b or len(members[a]) + len(members[b]) > 60:
            continue
        if c < .5 and close(members[a], members[b]) < .2:
            continue
        if c < .6 and any(other_company(P[i], P[j]) for i in list(members[a])[:20] for j in list(members[b])[:20]):
            continue
        G.join(a, b)
        r = G.find(a)
        members[r] = members.pop(a, set()) | members.pop(b, set()) | members.get(r, set())
    for a, b in same:
        if a in P and b in P and not (P[a]["m"] and P[b]["m"] and not P[a]["m"] & P[b]["m"]):
            G.join(a, b)
    # one problem AI solved, by its name (two rare capitalised words: "Birch", "Swinnerton")
    named = defaultdict(list)
    for p in P.values():
        head = (p["t"] or p["x"])[:220]
        if SOLVED.search(head):
            rare = {w for w in re.findall(r"\b[A-Z][a-z]{3,}", head) if w.lower() not in STOP and df.get(w.lower(), 0) <= 30}
            for a in rare:
                for b in rare:
                    if a < b:
                        named[a, b].append(p["id"])
    for ids in named.values():
        for b in ids[1:]:
            if abs((P[ids[0]]["at"] - P[b]["at"]).total_seconds()) < 5 * 86400:
                G.join(ids[0], b)
    # one complaint about one maker: refusals, cost, quality and so on
    theme = defaultdict(list)
    for p in P.values():
        head = p["t"] or p["x"][:260]
        if p["launch"] or p["maker"] or not (FAILS.search(head) or SAFETY.search(head)):
            continue
        org = maker_of(p, fr_by)
        for name, rx in THEMES:
            if org and rx.search(head):
                theme[org, name].append(p["id"])
                break
    for ids in theme.values():
        for b in ids[1:]:
            G.join(ids[0], b)
    out = defaultdict(list)
    for id_ in P:
        out[G.find(id_)].append(P[id_])
    return list(out.values())


# ---------------------------------------------------------------- scoring

ROBOT = re.compile(r"\b(?:robot(?:s|ics)?|humanoids?)\b", re.I)


def on_robots(ev):
    """Clearly about robots, and noticed: robotics is one of the fields the site follows, whoever filed the story."""
    return len(ev) >= 2 and sum(bool(ROBOT.search(p["text"])) for p in ev) * 4 >= len(ev) * 3 and max(v for p in ev for v in [0, *p["h"].values()]) >= 1.2


def kind_of(ev, fr_by):
    """What sort of event it is, from fixed rules on its strongest posts."""
    posts = sorted(ev, key=lambda p: -max(p["h"].values(), default=0))[:6]
    head = " ".join(p["t"] or p["x"][:200] for p in posts)
    top = posts[0]
    if sum(1 for p in ev if p["launch"]) >= max(1, len(ev) * .25):
        return "release"
    if top.get("mn") and top.get("c") == "models" and RELEASE.search(top["t"]) and not FAILS.search(top["t"]):
        return "release" if (top.get("cov") or 1) >= 2 or top["m"] else "product"
    if not FAILS.search(top["t"] or top["x"][:200]) and (any(p["f"] for p in posts[:3]) or on_robots(ev) or len(SOLVED.findall(head)) >= 2 and AI.search(head)
                                       and re.search(r"conjecture|theorem|open problem|clinical trial|prize problem", head, re.I)):
        return "solved"
    votes = Counter(l for p in posts if not p["maker"] for l in p["lanes"].values() if l in ("made", "limits"))
    said = [p for p in posts if not p["maker"]][:3]
    if sum(any(rx.search(p["t"] or p["x"][:260]) for _, rx in THEMES) for p in said) * 2 > len(said) and FAILS.search(head) or SAFETY.search(top["t"]) \
            and AI.search(head) or not top["maker"] and FAILS.search(top["t"] or top["x"][:200]) and (top["m"] or AI.search(top["text"])):
        return "limits"
    if TOOL.search(top["t"]) and not top["m"]:
        return "tool"
    if PRODUCT.search(top["t"] or top["x"][:200]) and (top["maker"] or top["src"] == "news"):
        return "product"
    if votes["made"] >= max(1, votes["limits"]) and (MADE.search(head) or top["lanes"]) or top.get("c") == "uses" or MADE.search(top["t"]) and top["m"]:
        return "made"
    if votes["limits"] * 2 >= len(said):
        return "limits"
    if TOOL.search(head):
        return "tool"
    return "says" if top["src"] in ("x", "voice", "bsky", "reddit", "hnc") and not top["maker"] else "news"


def score(ev, now, half=HALF_H):
    """(score, {site: points}, independent voices)"""
    site = defaultdict(list)
    people = set()
    for p in ev:
        fade = .5 ** (max(0, (now - p["at"]).total_seconds() / 3600) / half)
        for s, h in p["h"].items():
            if s == "news":
                continue
            w = (2 ** h - 1) * SITE_W[s] * fade * (.45 if p["maker"] else 1) * (.6 if s == "yt" and HYPE.search(p["t"]) else 1)
            site[s].append(w)
        who = p["pid"] or p["au"] or (p.get("by") if p["src"] == "news" else "")
        if who and not p["maker"]:
            people.add((who, fade))
    pts = {}
    for s, v in site.items():
        v.sort(reverse=True)
        pts[s] = sum(x * .5 ** i for i, x in enumerate(v[:6]))
    news = [p for p in ev if "news" in p["h"]]
    if news:  # four stories on one event are one event with all their outlets
        fade = max(.5 ** (max(0, (now - p["at"]).total_seconds() / 3600) / half) for p in news)
        pts["news"] = (2 ** news_heat(sum(p.get("cov") or 1 for p in news), any(p.get("tier") == 1 for p in news)) - 1) * fade
    leaders = {p["pid"] for p in ev if p["pid"]}
    voices = sum(f for _, f in people)
    total = sum(pts.values()) + .7 * math.log2(1 + voices) + .5 * min(4, len(leaders))
    return total, pts, len({w for w, _ in people})


def ident(ev, old):
    """An event keeps its id between runs as long as it shares its posts, so 'already seen' works."""
    ids = {p["id"] for p in ev}
    best = max(((len(ids & set(o["ids"])) / max(1, min(len(ids), len(o["ids"]))), k) for k, o in old.items()), default=(0, ""))
    if best[0] >= .4:
        return best[1]
    first = min(ev, key=lambda p: (p["at"], p["id"]))
    return hashlib.sha1(first["id"].encode()).hexdigest()[:10]


def lead_of(ev, kind):
    """The post that says best what happened: a written headline, then the biggest."""
    def rank(p):
        v = max(p["h"].values(), default=0)
        v += 1.3 if p["src"] == "news" else .3 if p["src"] in ("hn", "reddit") else 0
        v += .3 if p["src"] == "news" and p.get("cov", 1) >= 3 else 0
        v -= .8 if HYPE.search(p["t"]) or p["src"] in ("hnc", "gh") else 0
        v -= .5 if kind != "release" and p["maker"] else 0
        v -= .5 if not p["t"] else 0
        v -= .7 if not p["t"] and len(p["x"]) < 60 else 0
        v += .5 if kind == "made" and (p.get("vid") or p.get("yt") or p.get("bvid")) else 0
        return v
    return max(ev, key=rank)


# ---------------------------------------------------------------- the page

def about_ai(ev):
    """Leaders also post about rockets, football and dinner."""
    return any(p["m"] or p["f"] or p["src"] == "news" or AI.search(p["text"]) for p in ev)


def shows_work(p):
    """Something made with the model, not the news that it exists."""
    if p["src"] == "news":
        return p.get("c") == "uses" or bool(MADE.search(p["t"]))
    lanes = {p["lanes"].get(k) for k in p["m"]} - {None}
    return "made" in lanes or "limits" in lanes and p["src"] == "yt" or bool(MADE.search(p["t"] or p["x"][:300]))


def showcases(rows, now, fr_by):
    """Projects too small to be an event of their own are shown together, one entry per model; so are complaints."""
    out, pools = [], defaultdict(list)
    for r in rows:
        keys = {k for p in r["ev"] for k in p["m"] if p["lanes"].get(k, r["kind"]) == r["kind"]} if r["kind"] in ("made", "limits") else set()
        if r["kind"] == "limits" and not any(FAILS.search(p["t"] or p["x"][:300]) and not HYPE.search(p["t"]) for p in r["ev"]):
            keys = set()  # "I tested it" says nothing about where it breaks
        if keys and r["score"] < BAR:
            # a video comparing three models belongs to the newest one
            k = max(keys, key=lambda k: (fr_by[k].get("d") or "", k))
            # models that came out together (Opus and Sonnet 5.6) share one entry, under the bigger name
            k = next(j for j, m in fr_by.items() if j == k or m.get("org") and m["org"] == fr_by[k].get("org") and m.get("mo") == fr_by[k].get("mo")
                     and re.findall(r"[\d.]+", j) == re.findall(r"[\d.]+", k) and when(m.get("d")) and when(fr_by[k].get("d"))
                     and abs(when(m["d"]) - when(fr_by[k]["d"])) < timedelta(days=3))
            pools[r["kind"], k].append(r)
        else:
            out.append(r)
    for (kind, k), rs in pools.items():
        ev = [p for r in rs for p in r["ev"]]
        if len(rs) < 3 or kind == "limits" and len({p["src"] for p in ev}) < 2:
            out += rs
            continue
        same = {j for j, m in fr_by.items() if j == k or m.get("org") and m["org"] == fr_by[k].get("org") and re.findall(r"[\d.]+", j) == re.findall(r"[\d.]+", k)}
        fit = [p for p in ev if (not p["m"] and p["src"] != "yt" or p["m"] & same) and (kind != "made" or shows_work(p))]
        ev = fit if len(fit) >= 3 else ev  # not the tutorials and the films of another model that came along
        total, pts, voices = score(ev, now)
        out.append({"ev": ev, "kind": kind, "pts": pts, "voices": voices, "score": total * KIND_W[kind], "pool": k})
    return out


def text_line(p, n=200):
    t = re.sub(r"https?://\S+", "", p["t"] or p["x"])
    t = re.sub(r"\s+", " ", t).strip()
    t = t.rstrip(":;, ")
    return t if len(t) <= n else t[:n].rsplit(" ", 1)[0].rstrip(",.;:") + "…"


GOOD = re.compile(r"\b(amazing|incredible|impress\w*|love|great|best|wow|huge|beautiful|excellent|freakishly good|game.?chang\w*|"
                  r"breakthrough|excited|finally|mind.?blow\w*|better|stunning|wonderful|brilliant|remarkable|strong)\b", re.I)
BAD = re.compile(FAILS.pattern[:-3] + r"|terrible|awful|bad|useless|concern\w*|worr\w*|danger\w*|wrong|hype|not (?:good|great|impressed)|skeptic\w*|"
                 r"slop|annoying|unusable|disagree|mistake)\b", re.I)


def reactions(ev, lead):
    """The strongest opinion for and against, by people who are not the maker: (for, against) posts or None."""
    good, bad = [], []
    for p in ev:
        text = f"{p['t']} {p['x']}" if p["src"] != "news" else ""
        if p is lead or p["maker"] or len(text) < 50 or p["src"] in ("gh", "yt", "news"):
            continue
        g, b = len(GOOD.findall(text[:500])), len(BAD.findall(text[:500]))
        w = max(p["h"].values(), default=0) + (1 if p["pid"] else 0) - (.8 if p["src"] == "hnc" else 0)
        if p["src"] != "hnc" and MADE.search(text[:300]) and b and not FAILS.search(text[:160]):
            continue  # someone showing what they built is not a critic
        if g > b:
            good.append((w, p["id"], p))
        elif b > g and (b - g >= 2 or FAILS.search(text[:200]) or p["pid"]):
            bad.append((w, p["id"], p))
    return (max(good)[2] if good else None), (max(bad)[2] if bad else None)


def small(p):
    """What the page needs to draw a post without loading the other files."""
    o = {"id": p["id"], "src": {"news": "story"}.get(p["src"], p["src"]), "t": p["t"][:240], "x": p["x"][:420], "at": p["at"].isoformat(timespec="minutes"),
         "e": round(p["e"]), "nc": p["nc"], "h": round(max(p["h"].values(), default=0), 2)}
    for k in ("u", "au", "an", "av", "by", "pid", "img", "yt", "vid", "bvid", "maker", "f", "hn"):
        if p.get(k):
            o[k] = p[k]
    if p.get("cov", 1) > 1:
        o["cov"] = p["cov"]
    if p["m"]:
        o["m"] = sorted(p["m"])
    return o


def missed(P, shown, now):
    """A check that does not trust the grouping: names and phrases that several people on two or more sites are posting
    about right now, with at least one big post, and that no event on Today mentions."""
    seen = norm(" ".join(p["text"] for ev in shown for p in ev["ev"]) + " " + " ".join(ev.get("t", "") for ev in shown))
    known = set(seen.split())
    got = defaultdict(list)
    for p in P.values():
        if now - p["at"] > timedelta(hours=60) or not AI.search(p["text"]):
            continue
        for n in set(re.findall(r"\b(?:[A-Z][\w.-]+ ){1,2}(?:[A-Z][\w.-]+|\d[\w.]*)|\b[A-Z]{2,}[\w.-]*\d[\w.]*", p["t"] or p["x"][:200])):
            n = n.strip(" .-")
            if any(w not in STOP and len(w) > 2 for w in norm(n).split()):
                got[norm(n)].append((p, n))
    out = []
    for key, l in got.items():
        ps = [p for p, _ in l]
        sites = {p["src"] for p in ps if p["src"] != "hnc"}
        who = {p["pid"] or p["au"] or p.get("by") for p in ps}
        hot = max(max(p["h"].values(), default=0) for p in ps if not p["maker"]) if any(not p["maker"] for p in ps) else 0
        if len(sites) >= 2 and len(who) >= 4 and hot >= 1.8 and not set(key.split()) <= known:
            top = max(ps, key=lambda p: max(p["h"].values(), default=0))
            out.append((hot * len(sites), l[0][1], text_line(top, 90)))
    out.sort(reverse=True)
    lines, used = [], set()
    for _, n, t in out:
        if t not in used:
            used.add(t)
            lines.append(f"{n}: {t}")
    return lines[:6]


MERGE_PROMPT = """You receive groups of posts and news stories about AI as JSON. Some groups are about the same event or the
same controversy (for example a launch and the maker's post about it, or several complaints about one restriction).
Name the groups that belong together. Only join groups about the same specific thing, not merely the same company or model.
Reply with only JSON: {"same": [["g3", "g7"], ["g1", "g9", "g12"]]}. If none belong together, reply {"same": []}."""

WHY_PROMPT = """You receive events in AI as JSON, each with its posts. For each event write:
- t: a clear factual headline of at most 80 characters saying what happened. Plain words, no hype, no clickbait.
- why: ONE plain sentence of at most 140 characters on why it matters to someone following what AI can and cannot do.
  Do not repeat the headline. Use only what the posts say; never invent facts, numbers or names.
- for: the id of the post with the strongest favourable opinion about it from someone who is not the maker, or "".
- against: the id of the post with the strongest critical opinion about it, or "".
Write in English. Reply with only JSON: {"events": {"e1": {"t": "", "why": "", "for": "", "against": ""}}}"""


def alike(a, b):
    """The model's word is not enough to join two groups: they must be the same kind of event (a launch is not the
    complaints about it) and share at least three telling words, names of makers and common AI words aside."""
    ma, mb = ({k for p in r["ev"] for k in p["m"]} for r in (a, b))
    if ma and mb and not ma & mb:
        return False  # a launch of Gemini is not a launch of Kimi, however alike the words are
    if a["kind"] != b["kind"] and {a["kind"], b["kind"]} & {"release", "limits", "solved"}:
        return False
    def telling(r):
        top = sorted(r["ev"], key=lambda p: -max(p["h"].values(), default=0))[:4]
        return {w for p in top for w in words(p, ()) if len(w) > 3 and not COMMON.fullmatch(w)}
    return len(telling(a) & telling(b)) >= 4


def ask_model(u, rows, state, now):
    """Which of the biggest groups are one event. The answer is kept, so runs without the model group the same way."""
    memo = state.setdefault("events", {})
    top = [r for r in rows if not r.get("pool")][:45]
    ask = {f"g{n}": [text_line(p, 130) for p in sorted(r["ev"], key=lambda p: -max(p["h"].values(), default=0))[:3]] for n, r in enumerate(top)}
    got = u.parse_json(u.chat(MERGE_PROMPT, json.dumps(ask, ensure_ascii=False), 4000, think="off"))
    if not isinstance(got, dict):
        raise ValueError("the reply was not an object")
    pairs, day = [], now.isoformat(timespec="minutes")
    for g in got.get("same") or []:
        g = list(dict.fromkeys(x for x in g if isinstance(x, str) and x in ask)) if isinstance(g, list) else []
        if 2 <= len(g) <= 5:
            g = [g[0]] + [x for x in g[1:] if alike(top[int(g[0][1:])], top[int(x[1:])])]
            ids = [max(top[int(x[1:])]["ev"], key=lambda p: max(p["h"].values(), default=0))["id"] for x in g]
            pairs += [[ids[0], b, day] for b in ids[1:]]
    old = [q for q in memo.get("joins") or [] if (when(q[2]) or now) > now - timedelta(days=DAYS)]
    memo.pop("same", None)  # joined without the check above
    memo["joins"] = old + [q for q in pairs if q[:2] not in [o[:2] for o in old]]
    return bool(pairs)


def write_reasons(u, events, by_id, notes):
    todo = [e for e in events if not notes.get(e["id"]) or e["n"] >= 1.6 * notes[e["id"]].get("n", 1)]
    def one(part):
        ask = {e["id"]: {"kind": e["kind"], "posts": [{"id": p["id"], "by": p.get("an") or p["au"] or p.get("by") or "", "maker": bool(p["maker"]),
                                                       "text": text_line({**p, "t": f"{p['t']} {p['x']}".strip()}, 260)} for p in by_id[e["id"]][:7]]} for e in part}
        try:
            return part, u.parse_json(u.chat(WHY_PROMPT, json.dumps(ask, ensure_ascii=False), 3000, think="off"))["events"]
        except (RuntimeError, ValueError, KeyError, TypeError) as e:
            u.log(f"  Event reasons failed: {e}")
            return part, {}
    with ThreadPoolExecutor(max_workers=2) as pool_:
        done = list(pool_.map(one, [todo[k:k + 2] for k in range(0, len(todo), 2)]))
    for part, got in done:
        for e in part:
            g = got.get(e["id"]) if isinstance(got, dict) else None
            if not isinstance(g, dict):
                continue
            ids = {p["id"] for p in by_id[e["id"]] if not p["maker"]}
            why, t = (re.sub(r"\s+", " ", str(g.get(x) or "")).strip() for x in ("why", "t"))
            notes[e["id"]] = {"t": t if 12 <= len(t) <= 110 else "", "why": why if 20 <= len(why) <= 220 else "", "n": e["n"],
                              "for": g.get("for") if g.get("for") in ids else "", "against": g.get("against") if g.get("against") in ids else ""}


def build(u, feed, state, model=False):
    """Writes docs/today.json. model: this run may ask the free AI model (merging and one-sentence reasons)."""
    load = lambda n: u.load(DOCS / n, {})
    fr, now = load("frontier.json"), u.NOW
    P = pool(feed, fr, load("voices.json"), load("x_found.json"), load("reddit_found.json"), now)
    add_heat(P, *normals(P))
    fr_by = {m["k"]: m for m in fr.get("models") or []}
    memo = state.setdefault("events", {})
    before = json.dumps([m.get("d") for m in fr.get("models") or []])
    settle_dates(P, fr, memo)
    if fr.get("models") and json.dumps([m.get("d") for m in fr["models"]]) != before:  # Models shows these dates too
        (DOCS / "frontier.json").write_text(json.dumps(fr, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")

    def ranked():
        rows = []
        for ev in group(P, fr, [q[:2] for q in memo.get("joins") or []]):
            if not about_ai(ev):
                continue
            total, pts, voices = score(ev, now)
            kind = kind_of(ev, fr_by)
            rows.append({"ev": ev, "kind": kind, "pts": pts, "voices": voices, "score": total * KIND_W[kind]})
        rows = showcases(rows, now, fr_by)
        rows.sort(key=lambda r: -r["score"])
        return rows
    rows = ranked()
    if model:
        try:
            if ask_model(u, rows, state, now):
                rows = ranked()
        except (RuntimeError, ValueError, KeyError, TypeError) as e:
            u.log(f"  Event grouping by the model failed: {e}")

    old, notes, past = memo.get("known") or {}, memo.get("notes") or {}, memo.get("size") or {}
    used, out, by_id = set(), [], {}
    for r in rows[:60] + [r for r in rows[60:] if r.get("pool")]:
        ev, kind = r["ev"], r["kind"]
        id_ = f"{kind}-{r['pool']}" if r.get("pool") else ident(ev, {k: o for k, o in old.items() if k not in used and "-" not in k})
        if id_ in used:
            continue
        used.add(id_)
        size, _, _ = score(ev, now, 1e9)
        hist = [h for h in past.get(id_) or [] if (when(h[0]) or now) > now - timedelta(hours=30)]
        if hist and id_ in old:  # older posts that only now joined the group are not growth
            had, last = set(old[id_]["ids"]), when(hist[-1][0]) or now
            same = [p for p in ev if p["id"] in had or p["at"] > last]
            was = score(same, now, 1e9)[0] if same else 0
            if was and size > was * 1.1:
                hist = [[t, round(v * size / was, 2)] for t, v in hist]
        before = [h for h in hist if now - (when(h[0]) or now) >= timedelta(hours=4)]
        grow = size / max(.5, before[0][1]) if before else 0
        if before:  # posts that were a day old by then no longer take off: a jump they'd explain is a regrouping
            aged = [p for p in ev if p["at"] < (when(before[0][0]) or now) - timedelta(hours=24)]
            grow = min(grow, 1.3 * size / max(.5, score(aged, now, 1e9)[0])) if aged else grow
        grow = round(grow, 2)
        past[id_] = (hist + [[now.isoformat(timespec="minutes"), round(size, 2)]])[-14:]
        r.update(id=id_, grow=grow, size=size, score=r["score"] * (1 + min(.3, max(0, grow - 1) * .3)) if grow else r["score"])
        out.append(r)
    out.sort(key=lambda r: -r["score"])
    # variety without quotas: each further event of one kind, and each further one about the same model, counts a bit less
    kinds, mods, picked = Counter(), Counter(), []
    rest = out[:]
    while rest and len(picked) < KEEP:
        def worth(r):
            ms = [r["pool"]] if r.get("pool") else {p["launch"] for p in r["ev"] if p["launch"]} or set().union(*(p["m"] for p in r["ev"][:3]))
            r["ms"] = ms
            return r["score"] * .9 ** kinds[r["kind"]] * .85 ** max((mods[m] for m in ms), default=0)
        best = max(rest, key=worth)
        best["rank"] = worth(best)
        rest.remove(best)
        kinds[best["kind"]] += 1
        for m in best["ms"]:
            mods[m] += 1
        picked.append(best)
    for r in [r for r in rest if r.get("pool") and r["kind"] == "made"][:8]:  # Today links every model's projects, big or not
        r["rank"], r["ms"] = r["score"], [r["pool"]]
        picked.append(r)

    events, posts = [], {}
    for r in picked:
        ev = sorted(r["ev"], key=lambda p: -(max(p["h"].values(), default=0) - (.6 if p["src"] == "hnc" else 0)))
        lead = lead_of(ev, r["kind"])
        good, bad = reactions(ev, lead)
        show = [lead] + [p for p in ev if p is not lead][:MAX_POSTS - 1] + [p for p in (good, bad) if p]
        show = list({p["id"]: p for p in show}.values())
        demo = next((p for p in sorted(ev, key=lambda p: (p["maker"], -max(p["h"].values(), default=0)))
                     if (p.get("vid") or p.get("yt") or p.get("bvid")) and not HYPE.search(p["t"]) and not NOT_LATIN.search(p["t"] or p["x"][:200])
                     and (r.get("pool") or max(p["h"].values(), default=0) >= 1)), None)
        if demo and demo not in show:
            show.append(demo)
        models = Counter(m for p in ev for m in p["m"])
        name = fr_by[r["pool"]]["n"] if r.get("pool") else ""
        stat = {"hn": max([(p.get("sig") or {}).get("hp") or 0 if p["src"] == "news" else p["e"] if p["src"] == "hn" else 0 for p in ev]),
                "x": max([(p.get("sig") or {}).get("xl") or 0 if p["src"] == "news" else p["e"] if p["src"] == "x" else 0 for p in ev]),
                "reddit": max([(p.get("sig") or {}).get("rd") or 0 if p["src"] == "news" else p["e"] if p["src"] == "reddit" else 0 for p in ev]),
                "yt": max([p["e"] if p["src"] == "yt" else 0 for p in ev]), "news": sum(p.get("cov") or 1 for p in ev if p["src"] == "news")}
        fields = Counter(p["f"] for p in ev if p["f"])
        e = {"id": r["id"], "kind": r["kind"], "t": f"What people are making with {name}" if name and r["kind"] == "made" else
             f"Where {name} falls short" if name else text_line(lead, 150), "why": "", "rank": round(r["rank"], 2), "size": round(r["size"], 2),
             "n": len(ev), "voices": r["voices"], "stat": {k: round(v) for k, v in stat.items() if v}, "at": max(p["at"] for p in ev).isoformat(timespec="minutes"),
             "from": min(p["at"] for p in ev).isoformat(timespec="minutes"), "lead": lead["id"], "demo": demo["id"] if demo else "",
             "for": good["id"] if good else "", "against": bad["id"] if bad else "", "m": list(dict.fromkeys(([r["pool"]] if name else sorted(lead["m"]) if len(lead["m"]) <= 2 else [])
                                       + [k for k, c in models.most_common(3) if c >= max(1, len(ev) * .3)]))[:3],
             "p": [k for k, _ in Counter(p["pid"] for p in ev if p["pid"]).most_common(3)], "f": fields.most_common(1)[0][0] if fields else "robots" if r["kind"] == "solved" and on_robots(ev) else "",
             "posts": [p["id"] for p in show], "pool": bool(name), "written": lead["src"] in ("news", "reddit", "hn")}
        if r["grow"] >= 1.4:
            e["grow"] = r["grow"]
        if name:
            e["t0"] = name
        events.append(e)
        by_id[r["id"]] = show
        posts.update({p["id"]: small(p) for p in show})
    if model:
        write_reasons(u, [e for e in events if e["rank"] >= BAR * .6][:16], by_id, notes)
    for e in events:
        n = notes.get(e["id"])
        if not n:
            lead = P[e["lead"]]
            if lead["src"] == "news" and lead["x"] and not (e["pool"] or feed_raw(feed, lead["id"])):
                e["why"] = lead["x"][:260]
                e["sum"] = 1  # the story's summary, until a reason is written
            elif e["pool"]:
                e["why"], e["sum"] = f"For example: {text_line(lead, 130)}", 1
            continue
        e["why"] = n.get("why") or ""
        if n.get("t") and not e["pool"]:
            e["t"] = n["t"]
        for k in ("for", "against"):
            if n.get(k) in e["posts"]:
                e[k] = n[k]
    on = [e for e in events if e["rank"] >= BAR][:12]
    ids = {e["id"] for e in on}
    lost = missed(P, [{"ev": r["ev"], "t": ""} for r in picked if r["id"] in ids], now)
    keep = {e["id"] for e in events}
    memo.update(known={r["id"]: {"ids": [p["id"] for p in r["ev"]][:40]} for r in picked}, notes={k: v for k, v in notes.items() if k in keep},
                size={k: v for k, v in past.items() if (when(v[-1][0]) or now) > now - timedelta(hours=30)})
    data = {"generated": now.isoformat(timespec="minutes"), "bar": BAR, "events": events, "posts": posts, "missed": lost,
            "models": {k: {"n": fr_by[k]["n"], "mo": fr_by[k].get("mo")} for e in events for k in e["m"] if k in fr_by},
            "fields": {f["k"]: f.get("n") or f["k"] for f in fr.get("fields") or []},
            "people": {q["id"]: q["n"] for q in load("voices.json").get("people") or [] if any(q["id"] in e["p"] for e in events)}}
    OUT.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    u.log(f"Today: {len(on)} events above the bar of {len(events)} saved, from {len(P)} posts" + (f"; not covered: {'; '.join(lost)}" if lost else ""))
    return data


def feed_raw(feed, id_):
    return any("s" + i["id"] == id_ and i.get("raw") for i in feed.get("items") or [])
