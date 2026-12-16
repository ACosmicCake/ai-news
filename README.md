# AI news

A personal AI news website that updates itself every 3 days. It runs for free on GitHub Pages
and works on a computer and on a phone (you can add it to your Android home screen).

Sections: model releases (with benchmark scores), research, industry, open source & tools,
robotics (with videos you can play on the page), posts from AI figures, and how people use AI.

## How it works

1. A scheduled GitHub Action (`.github/workflows/update.yml`) runs `scripts/update_feed.py` every 3 days (you can also start it from the Actions tab).
2. The script reads free sources listed in `config/sources.json`: lab and company blogs, tech news
   sites, Hugging Face papers and trending models, GitHub releases, YouTube channels, Bluesky
   accounts, AI figures' blogs, Reddit and Hacker News.
3. DeepSeek V4.1 Flash on OpenCode Zen filters the new stories, sorts them into sections and
   writes a short summary of each. For new model releases it reads the announcement page and pulls
   out the benchmark scores. A score is kept only if the same number appears on that page.
4. The results go into `docs/feed.json`, which the website in `docs/` shows.

## Setup (one time)

1. **API key.** Create an OpenCode Zen API key at https://opencode.ai/zen. In this repository go to
   Settings → Secrets and variables → Actions → New repository secret, name it `OPENCODE_API_KEY`
   and paste the key.
2. **Website.** Settings → Pages → Build and deployment: Source "Deploy from a branch",
   Branch `main`, folder `/docs`. Save. The address appears on the same page after a minute.
3. **First run.** Actions tab → "Update AI news" → Run workflow. After it finishes (a few
   minutes), reload the website.
4. **Phone.** Open the website in Chrome on your phone, tap the ⋮ menu → "Add to Home screen".

## Changing things

- **Model:** the job uses `deepseek-v4.1-flash`. This is the paid model (about $0.30 per million words in); add credit on OpenCode Zen. If OpenCode renames it,
  the run fails with a message listing the models that exist. Set the one you want under
  Settings → Secrets and variables → Actions → Variables → `AI_MODEL`.
  Any OpenAI-compatible service also works: set `AI_API_BASE` to its URL.
- **Sources:** edit `config/sources.json`. Sources that fail are skipped and listed under
  "Sources and status" at the bottom of the website.
- **How often:** edit the `cron` line in `.github/workflows/update.yml`.

## Limits

- **Posts on X (Twitter)** can't be collected for free: X charges for API access. The site shows
  AI figures' posts from Bluesky and their blogs instead, and when an article embeds a post from X,
  the story gets a "Show post from X" button that plays it on the page.
- Free models can be slow, rate-limited or withdrawn. The free tier may use what you send it to
  improve the model; the job only sends public news text.
- Some sites block automated readers. Those show as failed in "Sources and status".
