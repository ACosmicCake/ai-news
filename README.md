# AI news

A personal AI news website that updates itself every 3 days. It runs for free on GitHub Pages
and works on a computer and on a phone (you can add it to your Android home screen).

Sections: model releases, Built with AI (creative things people make), research, products & industry,
open source & tools, robotics, and AI figures & interviews.

Model releases are tracked in every modality (text, image, video, audio, robotics, 3D and world
models) from any company. Each release card shows its real output: images and videos from the
launch page, and output-only videos and posts made with the model (no reviews or talking heads),
plus "Try it" links to demo apps. Releases whose model is in the top 5 of a public leaderboard
(LMArena) get a Frontier badge.

**From Reddit:** the big posts of the week from r/accelerate and r/singularity (set in `docs/reddit.json`),
in their own section and as "Top on Reddit" on the main page. Reddit turns away the news job's servers, so
the job gets the live top posts through a mirror of Reddit's top RSS (rss2json), with Reddit's own top feed
and the Arctic Shift archive as fallbacks. That brings the real upvotes, comment counts, selftext, pictures
and Reddit-hosted videos into `docs/reddit_found.json` (free: no AI model calls). The job also adds what
the AINews newsletter's "AI Reddit Recap" (summaries and what commenters said), Bluesky posts linking to
these subreddits, and Hacker News stories say about the same posts. Your own browser also tries to load the
live top posts from Reddit when you open the site (kept for an hour), and those refresh or override the
saved ones where both have a post.

Pin a post on your device: paste its link at the bottom of the Reddit section, or, on Android with the site
added to your home screen, share the post from the Reddit app and pick "AI news". To pin one for everyone, add
it to `pinned` in `docs/reddit.json` (its id is the part after `/comments/` in its link). That file also sets
the subreddits, the upvote minimums and the period.

**From X:** the latest original posts from the AI labs, builders and researchers listed in `docs/x.json`
(OpenAI, Anthropic, Google DeepMind, the open-model labs, video and voice tools, robotics companies and
AI figures), in their own section and as "Top on X" on the main page. The news job reads each account's
newest posts through X's public web client (a guest token; no paid API or login needed) on every run, and
the daily run refreshes them for free. It keeps the last two weeks of posts in `docs/x_found.json` with
the full text (long posts and articles included), links, pictures, videos, quoted posts, link cards and
like, reply, repost and view counts. Edit the accounts list, the days kept and the minimum likes in
`docs/x.json`.

**Compare two models:** tap "Compare" on any release card (or "Compare two" above the model
releases) to see two releases side by side: their shared benchmarks as paired bars, the scores only
one of them reports, key facts, and what each one made. The other model is picked for you (same
kind of model, most benchmarks in common) and can be changed. The page address can be shared.

## How it works

1. A scheduled GitHub Action (`.github/workflows/update.yml`) runs `scripts/update_feed.py` every 3 days (you can also start it from the Actions tab), and every day it refreshes just the Reddit and X posts (free).
2. The script reads free sources listed in `config/sources.json`: lab and company blogs, tech news
   sites, Hugging Face papers and trending models, GitHub releases, YouTube channels, Bluesky
   accounts, AI figures' blogs, Hacker News and Chinese AI news sites (QbitAI, InfoQ China, Leiphone,
   Pandaily, SCMP Tech, ChinaTalk) so launches from Chinese labs show up early, written up in English.
3. DeepSeek V4.1 Flash on OpenCode Zen filters the new stories, sorts them into sections and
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

1. **API key.** Create an OpenCode Zen API key at https://opencode.ai/zen. In this repository go to
   Settings → Secrets and variables → Actions → New repository secret, name it `OPENCODE_API_KEY`
   and paste the key.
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
`daily` refreshes the Reddit and X posts; `reddit` or `x` refreshes only one of them;
`probe` is a free check of the YouTube and Bluesky searches; `collect` / `apply` are for testing.

## Changing things

- **Model:** the job uses `deepseek-v4.1-flash`. This is the paid model (about $0.30 per million words in); add credit on OpenCode Zen. If OpenCode renames it,
  the run fails with a message listing the models that exist. Set the one you want under
  Settings → Secrets and variables → Actions → Variables → `AI_MODEL`.
  Any OpenAI-compatible service also works: set `AI_API_BASE` to its URL.
- **Sources:** edit `config/sources.json`. Sources that fail are skipped and listed under
  "Sources and status" at the bottom of the website.
- **How often:** edit the `cron` line in `.github/workflows/update.yml`.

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
