# AI news

A personal AI news website that updates itself about every 2 hours and ranks every story by measured importance.
It runs for free on GitHub Pages, with OpenRouter's free AI models for the write-ups, and works on a
computer and on a phone (you can add it to your Android home screen).

**Five places, all linked.** *Today* shows the events that matter since your last visit (at most twelve, fewer on a quiet
day), then "You're caught up". *Models* shows each frontier model by medium: what people made with it, where it breaks, what they
say, the news, and what it is connected to. *Solved* is what AI is solving in maths, biology, medicine, robotics,
computing and science. *People* is what AI's leaders say, by person or topic. *Feed* is everything, by source. Every
post opens inside the app with its comments, and its models, people and fields are links. Search covers all of it.
Follow a model, person or field and it moves up in Today; the Android app can notify you. Leaderboards, comparing two
releases, saved posts and the sources are in the menu.

**Today ranks events, not posts** (`scripts/events.py`, which writes `docs/today.json`). Every story, post and video
about the same thing is grouped and its attention added up. A post counts by how big it is for its own site (a normal
one 1, one in the top tenth 3), a lab's own posts count less than half, and more sites, outlets and AI leaders raise an
event. Half of a post's weight is gone after 36 hours. Problems solved, projects, failures and frontier releases count
more; product updates and small tools less (`KIND_W`). An event under the bar (`BAR`) is not on Today. Projects too
small to be an event of their own are shown together per model. A free AI model helps join groups and writes the one-line
reasons and headlines; it never sets the order, and Today works without it.

Today opens at once from the copy kept on the device, also without a connection, and tapping *Today* at the top of the
page checks for news. The Android app notifies by the same events and ranks (`Alerts.java`).

**Ranking single stories.** No AI model decides what matters. Each story gets an attention score from signals anyone can
check: Hacker News points and comments, how many outlets covered it, Reddit upvotes and X likes for it,
Hugging Face upvotes and likes and GitHub stars, whether it comes from the maker's own page or a major
newsroom, and its leaderboard rank. The front page and "Top now" divide that score by age (half of it every
48 hours). Your browser recalculates the order whenever you open the page and reads the Hacker News front
page live. Each story's "Why it ranks here" shows its signals, and "Sources and ranking" in the menu shows
the formula. It is in `attention()` in both `scripts/update_feed.py` and `docs/index.html`.

**The frontier right now.** Models lists the AI models people are talking about most, and for
each one what people made with it, where it breaks and what they say. Nobody keeps the list up to date by
hand: on every run the job (`scripts/frontier.py`) picks the models from the new releases on the site, the
top 3 of every public leaderboard, product names that keep coming up in the news ("OpenAI's Skydive") and
the `watch` list in `config/frontier.json`. Older versions give way to the newest one of the same model.

For each model it searches Reddit (through the rss2json mirror and the Arctic Shift archive), Hacker News
(stories and the top comments under them), YouTube, Bluesky and GitHub, and adds the X posts, Voices takes
and stories the site already has. Posts from the maker's own accounts and channels, from sites that resell
access to models (Higgsfield, Freepik, Krea and others) and anything that reads like an advert are left out;
the maker's own people are marked "Maker" and count half. Every post goes in one of three lanes:

- **Made with it:** videos, pictures, apps, games and repos people built or generated with it.
- **Where it breaks:** failures, tests, comparisons and complaints.
- **What people say:** opinions from people using it.

Posts rank by attention on their own site (upvotes, points, views, likes, stars, on a log scale), halving
every week. Models rank by the attention people give them now (the top 25 posts, halving every five days),
plus a little for a leaderboard place and for being new. No more than two models of one kind lead the front
page, so video and image models are not drowned out by chatbots. Each model has its own page, and
"Frontier models" lists them all. Eight models are searched on each two-hourly run (sixteen on the
six-hourly one), so each is searched again within about six hours. No AI model is used.

**What AI is solving.** Results AI is getting in maths, biology, medicine, robotics and physics, chemistry
and the other sciences: open problems solved, discoveries, designs, robots doing real work. They come from
the stories on the site and from Hacker News and Reddit searches for each field, are ranked by attention
(halving every ten days) and show the top Hacker News comments under the biggest ones. The fields, their
searches and the words that place a story in a field are in `fields` in `config/frontier.json`.

**Leaderboards** (under About): the top 10 of LMArena's boards, and Artificial Analysis's too when
`ARTIFICIAL_ANALYSIS_API_KEY` is set. "New" marks a model that entered a top 10 in the last two weeks.

**It checks itself.** Every update looks for names that several people on two or more sites are posting about and that
no event on Today mentions, and lists them in the run's log and in "Sources and ranking". After every update, `scripts/check_site.py` checks what the job wrote (enough
stories, frontier models with posts, the voices, valid files, and that the page's script parses). If
something is broken nothing is published, the site keeps its last good version, and the run fails, so
GitHub emails you. Each source is asked on its own: one that fails keeps its saved posts, and "Sources &
ranking" on the site lists which worked.

**What AI leaders say (Voices).** The takes of about 55 people listed in `config/people.json`: lab leaders,
researchers, safety people and critics, analysts and podcasters, builders and investors. It collects their
own posts on X (posts about AI only), their essays and blog posts, their interviews and podcast
appearances, and news stories that name them in the headline, into `docs/voices.json` (free: no AI model).
Takes are ordered by attention for that person (X likes against their usual likes; essays and interviews
count more), halving every three days, with at most three per person. You can filter by group, by kind of
take or by person. Edit the people, their X handles, feeds and the names to look for in `config/people.json`.

Sections: model releases, Built with AI (creative things people make), research, products & industry,
open source & tools, robotics, and AI figures & interviews.

Model releases are tracked in every modality (text, image, video, audio, robotics, 3D and world
models) from any company. Each release card shows its real output: images and videos from the
launch page, and output-only videos and posts made with the model (no reviews or talking heads),
plus "Try it" links to demo apps. Releases whose model is in the top 5 of a public leaderboard
(LMArena) get a Frontier badge.

**From Reddit:** the big posts of the week from r/accelerate and r/singularity (set in `docs/reddit.json`),
under Reddit in Feed and wherever they matter elsewhere. Reddit turns away the news job's servers, so
the job gets the live top posts through a mirror of Reddit's top RSS (rss2json), with Reddit's own top feed
and the Arctic Shift archive as fallbacks. That brings the real upvotes, comment counts, selftext, pictures
and Reddit-hosted videos into `docs/reddit_found.json` (free: no AI model calls). The job also adds what
the AINews newsletter's "AI Reddit Recap" (summaries and what commenters said), Bluesky posts linking to
these subreddits, and Hacker News stories say about the same posts. Your own browser also tries to load the
live top posts from Reddit when you open the site (kept for an hour), and those refresh or override the
saved ones where both have a post.

Pin a post on your device: paste its link in "Saved and following", or, on Android with the site
added to your home screen, share the post from the Reddit app and pick "AI news". To pin one for everyone, add
it to `pinned` in `docs/reddit.json` (its id is the part after `/comments/` in its link). That file also sets
the subreddits, the upvote minimums and the period.

**From X:** the latest original posts from the AI labs, builders and researchers listed in `docs/x.json`
(OpenAI, Anthropic, Google DeepMind, the open-model labs, video and voice tools, robotics companies and
AI figures), under X in Feed and wherever they matter elsewhere. The news job reads each account's
newest posts through X's public web client (a guest token; no paid API or login needed) on every run, and
the daily run refreshes them for free. It keeps the last two weeks of posts in `docs/x_found.json` with
the full text (long posts and articles included), links, pictures, videos, quoted posts, link cards and
like, reply, repost and view counts. Edit the accounts list, the days kept and the minimum likes in
`docs/x.json`.

**Compare two models:** open "Compare two releases" in the menu
to see two releases side by side: their shared benchmarks as paired bars, the scores only
one of them reports, key facts, and what each one made. The other model is picked for you (same
kind of model, most benchmarks in common) and can be changed. The page address can be shared.

## How it works

1. A scheduled GitHub Action (`.github/workflows/update.yml`) runs `scripts/update_feed.py`. GitHub skips many
   scheduled runs, so it is asked every half hour and `scripts/plan_run.py` decides what is due, or that nothing is:
   - about every 2 hours, mode `fresh` (an AI model only for Today's one-line reasons): it reads every source, adds new stories with their
     own headline and opening lines (marked "Just in"), refreshes the Reddit and X posts (X every 6 hours)
     and re-ranks every story. A story gets in on evidence, not judgement. It has to come from a source
     listed in `config/sources.json`, the maker's own site, a major newsroom, or a source with a bar to clear
     (Hacker News points, Hugging Face upvotes, GitHub stars, a leaderboard). Anything else needs three
     outlets reporting the same event. Reports of the same event become one story and count as its
     coverage.
   - about every 6 hours, mode `normal`: the AI model writes up the new and "Just in" stories (steps 3–6),
     most important first, and removes "Just in" stories it would not keep. The news itself is published before
     this starts, so a slow or failing AI model cannot hold it up; a write-up that breaks off is tried again two
     hours later.
   You can also start either from the Actions tab.
2. The script reads free sources listed in `config/sources.json`: lab and company blogs, tech news
   sites, Hugging Face papers and trending models, GitHub releases, YouTube channels, Bluesky
   accounts, AI figures' blogs, Hacker News and Chinese AI news sites (QbitAI, InfoQ China, Leiphone,
   Pandaily, SCMP Tech, ChinaTalk) so launches from Chinese labs show up early, written up in English.
3. A free model on OpenRouter (or DeepSeek V4.1 Flash on OpenCode Zen) filters the new stories, sorts them into sections and
   writes a short summary of each. For new model releases it reads the announcement page and pulls
   out the benchmark scores. A score is kept only if the same number appears on that page.
4. For each release it searches for real output: the announcement page (following news articles'
   links to the maker's page), YouTube (regular videos, not Shorts), Bluesky (when signed in) and
   Hugging Face demo apps. The model keeps only items that are the output itself. Releases with
   fewer than two outputs are searched again on the next runs (up to 6), as people post results.
5. It reads LMArena's public leaderboards; a model newly entering a top 10 becomes a story.
6. A repair pass then goes over every story from the last weeks, new and old, and fills in gaps:
   - releases without scores or launch pictures: it reads the release's official pages (links in the
     story, the page a newsletter or Bluesky post points to, the model's own Hugging Face card, and
     news coverage when those have no numbers) and pulls out scores, key facts and launch pictures;
   - stories about the same model are merged into one card ("Also covered by ...");
   - Google News links are swapped for the real article; stories with no picture get one from the
     page they point to; releases without a model name are named;
   - other people's fine-tunes, merges and re-uploads of a lab's model are removed from releases,
     and launch pictures that are headshots, logos, stock photos or thumbnails are dropped.
   A maker's page that only fills in with JavaScript (Kling, for example) is opened in headless Chrome
   to read it. Sites that turn automated readers away are left alone.
   Each gap is retried on the next runs and given up on only after several tries.
7. A site check counts what is still missing. It is printed at the end of the run log and shown on
   the site under "Sources and status".
8. The results go into `docs/feed.json`, which the website in `docs/` shows.

## Setup (one time)

1. **API key.** Create an OpenRouter key at https://openrouter.ai/keys. In this repository go to
   Settings → Secrets and variables → Actions → New repository secret, name it `OPENROUTER_API_KEY`
   and paste the key. The job then uses OpenRouter's best free model (an id ending in `:free`), picked
   at the start of each run. Free models allow 1000 requests a day once the account has bought at least
   10 credits (50 a day without), and 20 a minute. The job keeps to at most 200 calls per write-up run
   (4 runs a day, so 800 at most), one every 3.2 seconds. (An `OPENCODE_API_KEY` secret for OpenCode Zen
   still works if there is no OpenRouter key.)
2. **Website.** Settings → Pages → Build and deployment: Source "Deploy from a branch",
   Branch `main`, folder `/docs`. Save. The address appears on the same page after a minute.
3. **First run.** Actions tab → "Update AI news" → Run workflow. After it finishes (a few
   minutes), reload the website.
4. **Phone.** Open the website in Chrome on your phone, tap the ⋮ menu → "Add to Home screen".

**Optional extras** (same place as the API key, as repository secrets):
- `BLUESKY_HANDLE` and `BLUESKY_APP_PASSWORD`: lets the job search Bluesky for images and videos
  people made with each new model (Bluesky search needs a signed-in account). Create an app
  password in Bluesky: Settings → Privacy and security → App passwords. Don't use your main password.
- `ARTIFICIAL_ANALYSIS_API_KEY`: a free key from artificialanalysis.ai adds their image, video and
  speech leaderboards to the Frontier badges.

Run modes (Actions tab → Run workflow → mode): `normal`; `notes` fills in Built with AI notes,
release output and leaderboards for stories already on the site; `images` adds pictures;
`fresh` adds new stories, refreshes Reddit and X and re-ranks, all without the AI model;
`daily` refreshes the Reddit and X posts; `reddit` or `x` refreshes only one of them;
`probe` is a free check of the YouTube and Bluesky searches; `collect` / `apply` are for testing.

## Android app

`android/` is a small app (about 30 KB, Android 8 or newer) that shows the site and sends a
notification when a story's attention score reaches the level you pick: only the biggest stories
(about 1–3 a day), important ones (5–10) or most new ones (15–25). It checks `feed.json` every 30
minutes, hour or 3 hours. No server or account is needed, and a story that grows later (more
Hacker News points, more outlets) is sent when it gets there. Tapping a notification opens the
story. It also tells you about the models, people and fields you follow on the site (`Follows.java`): at most three
per check, and one per person every 12 hours. Sharing a link from the Reddit app to "Pin in AI news" pins it under
Saved and following.

Settings: the **Notifications** entry in the site's menu inside the app, or long-press the app icon.
Phones that save battery hard (Unihertz, Xiaomi and others) can pause the background check; the
settings have a button to let it run.

To build it (Android SDK and JDK 17–21; Android Studio's own JDK 25 is too new for this Gradle):

```
cd android
./gradlew assembleRelease
```

The APK is `android/app/build/outputs/apk/release/app-release.apk`. It is signed with this
computer's Android debug key, so later builds from the same computer install over it; a build from
another computer needs the old app uninstalled first. `assembleDebug` makes a test copy
(`…ainews.debug`) that reads the site from `http://127.0.0.1:8765/` and the feed from port 8767
(use `adb reverse`).

## Changing things

- **Model:** with an OpenRouter key the job picks a free model itself. To choose one, set it under
  Settings → Secrets and variables → Actions → Variables → `AI_MODEL` (for example an id ending in `:free`).
  `AI_VISION_MODEL` is the model that reads benchmark charts, and `AI_MAX_CALLS` changes the per-run budget
  (lower it to 45 if the account gets only 50 free requests a day, and run the write-ups once a day). If
  the day's free requests run out, the run stops calling the model and keeps what it has. The rest stay
  on the site as "Just in" stories until the next run. Any OpenAI-compatible service also works: set
  `AI_API_BASE` to its URL.
- **Sources:** edit `config/sources.json`. Sources that fail are skipped and listed under
  "Sources and status" at the bottom of the website.
- **How often:** each run books the next one through the environment `pause` (repository Settings → Environments), whose
  wait timer is the time between updates in minutes. The `cron` line in `.github/workflows/update.yml` is the backup.
- **People on Voices:** edit `config/people.json` (see its `_help`).
- **Frontier models and What AI is solving:** edit `config/frontier.json` (see its `_help`): models to
  always follow or never follow, the makers' and resellers' account names, subreddits per kind of model,
  and the fields.
- **What counts on Today:** `KIND_W`, `BAR` and `HALF_H` at the top of `scripts/events.py`. `RUN_MODE=events python
  scripts/update_feed.py` rebuilds only `today.json` from the saved files.
- **Ranking single stories:** the weights and the 48-hour half-life are in `attention()` and `RANK_HALF_LIFE_H` in
  `scripts/update_feed.py`, and in `SIG` in `docs/index.html`. Change both together.

## Limits

- **Posts on X (Twitter):** X's official API is paid, so the From X section reads the public web client
  with a guest token, one account at a time. That shows an account's newest few original posts (not
  replies, search results or older posts), so the section covers the accounts listed in `docs/x.json`
  and the last two weeks kept in `docs/x_found.json`. If X turns the job's server away, the saved posts
  stay and the next run tries again. The daily AI News roundup (in the Latent Space feed) still turns
  the big X posts it links into stories with a "Show post from X" button; Bluesky search finds the
  most-liked AI posts there; and articles that embed an X post get the same button.
- Free models can be slow, rate-limited or withdrawn. The free tier may use what you send it to
  improve the model; the job only sends public news text.
- Some sites block automated readers (Reddit, VentureBeat, Substack, and Physical Intelligence's
  pi.website). Reddit's official API also stopped taking new apps in 2026, so the Reddit section gets its
  live posts through rss2json's mirror of Reddit's top RSS (with Reddit's public top feed and the Arctic
  Shift archive as fallbacks) and the browser's own Reddit request. If all of them fail, those sources show
  as failed in "Sources and status" and the posts found through the AINews newsletter, Bluesky and Hacker
  News remain.
