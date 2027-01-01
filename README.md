# ClipForge — free autopost clip pipeline

Fetch clips → auto-edit for vertical feeds → auto-post to TikTok / YouTube Shorts /
Instagram Reels / Facebook Pages. **Everything in this system is free**: yt-dlp,
FFmpeg, Whisper, official upload APIs with free tiers, and GitHub Actions as the
free 24/7 runner. No server, no payment.

⚠️ **Copyright**: only fetch from sources you have the right to use — creators who
explicitly invite clipping, or free-license stock (Pexels/Pixabay). The whitelist
in `config.json` is exactly that safety gate. Reposting films/TV raw will get your
pages struck.

## Project layout

```
config.json          your sources, edits, post targets
main.py              CLI: python main.py once / youtube-auth
clipforge/
  doctor.py          `main.py doctor` — validates deps, accounts + every credential
  creds.py           GUI-saved credentials (secrets/credentials.json); env vars still win
  accounts.py        multiple accounts per platform + per-account daily quotas
  caption.py         per-platform captions: length, hashtags and CTA per network
  quality.py         pre-publish gate: silence, black renders, duplicates, blocklist
  learn.py           hook performance loop (learns which openers earn views)
  trends.py          what is trending now (free signals) + local-model clip ideas
  locking.py         cross-process posting lock (no double posts)
  fetch.py           yt-dlp whitelist + Pexels/Pixabay stock
  highlight.py       one long video → its best 62–95 s moments (heuristics; optional LLM re-rank)
  framing.py         subject-aware 9:16 framing: follows faces (re-aimed only on shot cuts), blurred-fit for
                     frames that will not fit a vertical window (optional: requirements-framing.txt)
  understand.py      where a thought starts/ends: pauses, finished sentences, shot cuts; pulls in
                     setup lines when a clip would open on "And that's why…" / "He drove away…"
  judge.py           optional LLM "viewer": reads the whole clip + surrounding lines, rejects or
                     trims clips a stranger could not follow (config: ai.judge)
  bench.py           measures this machine's real transcription speed (doctor reads it)
  edit.py            9:16 crop, punch-in zoom, watermark (ffmpeg)
  subtitles.py       optional burned-in captions (faster-whisper)
  posters/           tiktok.py youtube.py instagram.py facebook.py
.github/workflows/   free scheduled runner (every 6h)
```

## Link your accounts — right in the GUI (no code editing)

Open the dashboard and everything you used to have to set as env vars can be
done from the **Setup & accounts** card at the top:

```bash
python main.py serve          # http://localhost:8787
# or python main.py tray      # tray icon + same dashboard
```

The card walks you through every step with per-platform instructions built in:

| Connect | How (in the UI) | Stored in |
|---|---|---|
| **TikTok** | save the app key + app secret once (one free developer app serves every account), then press **Connect →** on an account and sign in on TikTok's own page | secrets/credentials.json |
| **YouTube** | paste your `client_secret.json` contents once → *Save secret*, then **Connect this channel** per account (a browser window opens to authorize; each channel gets `secrets/token_youtube_<account>.json`) | secrets/ |
| **Instagram** | save the Meta app id + secret once, then **Connect →** — the app reads `/me/accounts` itself and files the page id + token, and the clip is hosted automatically so Reels never need a pasted URL | secrets/credentials.json |
| **Facebook** | save the Meta app id + secret once, then **Connect →** | secrets/credentials.json |
| **Stock** | Pexels/Pixabay free API keys for zero-copyright filler clips | secrets/credentials.json |

`python main.py connect tiktok|instagram|facebook [--account primary] [--page <id>]`
does the same thing from a terminal. The sign-in happens on the provider's own
page — ClipForge never asks for, sees or stores a password, so this keeps
working when they change their login screen and cannot get an account flagged
for automated logins. What it stores is a token that renews itself:

- **TikTok** access token 24 h, refresh token 365 days, rotated on every refresh.
  Register the redirect URI `http://127.0.0.1:8790/callback` in your app; override
  with `CLIPFORGE_OAUTH_REDIRECT` if you registered something else.
- **Meta** page token 60 days, renewed from the long-lived user token indefinitely.
- **YouTube** refresh token, renewed automatically by the Google client.

One limit worth knowing before you plan around it: TikTok only allows **public**
posts from an app that has passed its content-posting **audit**. Until that audit
lands, TikTok accepts the post but keeps it private (`unaudited_client_can_only_
post_to_private_accounts`), and ClipForge tells you exactly that instead of
quietly succeeding. YouTube Shorts has no such gate.

**Instagram needs the clip at a public URL**, because the Reels API takes a link
and fetches the file itself — it cannot accept an upload. KClips now does that
step for you: set `GITHUB_HOST_TOKEN` (a fine-grained token with `Contents: read
and write` on one repo) and `GITHUB_HOST_REPO` (`owner/name`), and each finished
clip is attached to a release in that repo, whose public download URL is handed
to the Reels API. Re-uploading the same file is free, and only the newest 20
uploads are kept, so a months-long run cannot grow the release forever. Set
`IG_PUBLIC_VIDEOS_BASE_URL` instead if you would rather host the files yourself
(Cloudflare R2, Netlify, any static host) — that still wins when both are set.

Each block has a **Validate** button that live-checks the token against the
platform's API (same checks as `doctor`), and an **include in pipeline runs**
toggle that turns the poster on/off without touching `config.json`. Values are
shown masked (only the last 4 chars) and there's a per-field **forget** link.
Real environment variables still take priority, so CI/GitHub-Actions setups
keep working unchanged.

The same card contains the rest of the setup:
- **Sources** — add/remove whitelisted channels (any yt-dlp URL, or
  `ytsearch3:topic`), pick a genre (`auto / ted / sitcom / action`), opt into
  full-episode posting, set per-source poll pacing, and (under each link) pin
  that source's clips to one or more **site + account** destinations — all saved
  into `config.json` for you. **self-source** turns on genre discovery (below).
- **Pipeline settings** — watermark text, daily post cap, clips per run,
  publishing mode (manual/automatic), hook voiceover, captions, karaoke: one click to save.
- **Accounts** — up to **10 accounts per platform**, each with its own
  credentials, on/off switch and **posts/day** (0–10), all from the same card.
  Every account row shows how much of today's quota it has used.

Nothing posts until you both *save an account* and *toggle its
“include in pipeline runs”* — and the welcome banner exits only when at least
one account is connected and one source list entry exists.

## Multiple accounts per platform (up to 10 each)

One account posting everything looks repetitive and caps your reach. Add more
accounts under any platform — TikTok, YouTube, Instagram, Facebook — up to ten
each, and the pipeline divides the work:

- **No duplicates, ever.** A clip carries a single `posted[platform]` flag, so
  once it goes out on one TikTok account it is *never* offered to another. Two
  accounts can't publish the same video; each account builds its own feed from
  different clips.
- **Quotas are per account.** Each account has a **posts/day** setting (default
  comes from `post.<platform>.max_per_day`, see below). When account A is done
  for the day the next clip goes to account B instead of waiting.
- **Spread, not stacked.** New clips go to the account with the fewest posts
  today, tie-broken by a stable hash of the clip id, so consecutive clips fan out
  across accounts (A, B, A, B …) instead of filling A first.
- **Ordering is deterministic.** The same batch always maps the same way, so a
  crashed run resumes without reshuffling who gets what.
- **A source can name its destinations.** Under each whitelist link, **＋
  destination** adds a site/app dropdown plus that site's account dropdown (by
  label). Add as many as you need; one site appears at most once because a clip
  has a single posted flag per platform. Leave the list empty for the old
  behaviour (every enabled site, best ready account). A named account is used
  even when its filters would normally hand the clip elsewhere, and a clip pinned
  to a site that is switched off stays queued — switching the site back on
  releases it instead of publishing somewhere the source never allowed. In the
  queue a pinned clip shows `1/2 sites` plus a named chip per destination
  (`YouTube/DailySync ✓`, `TikTok/Main …`), and a `held:` chip when every named
  site is off.

Credentials are namespaced per account (`TIKTOK_ACCESS_TOKEN__<account>`) in the
same 0600 store, and the **primary** account keeps using the plain names —
existing single-account setups and CI environment variables need no migration.

### Keeping the 24-hour login alive

TikTok access tokens expire after about a day — the classic "it worked yesterday"
failure of an always-on pipeline. Paste each account's **refresh token** plus the
app's **app key / app secret** (TikTok developer portal → your app) into the same
card and the system renews the access token itself before it expires: the
account chip shows `token 22h left`, and a **Refresh token** button lets you mint
one on demand. Refreshes happen automatically before posting once 80% of the
lifetime is gone; if a refresh fails the saved token is still used, so a network
blip never stops a run. `main.py doctor` shows the remaining lifetime per account.

## The classic way (env vars / GitHub Actions secrets)

If you'd rather not use the dashboard, every credential in the table above can
be set the old way:

## Quick start (local run)

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
# optional big-tiktok captions:
pip install -r requirements-subtitles.txt
# Windows users: install ffmpeg.org build, mac: brew install ffmpeg

# 1. Edit config.json: add clip-friendly channel URLs to sources.whitelist
#    (any yt-dlp URL works, including https://www.youtube.com/@CreatorName
#     and ytsearch5:some topic)
# 2. Set env vars for any poster you enable (see table below)
# 3. Dry run (edit only, nothing posted):
python main.py once --no-post
```

Edits appear in `data/out/`, always 720×1280 with watermark, ready to inspect
before you ever post one.

## Trial editing branch (local only, no posting)

`edit-trial` is the first trial editing flow. It takes any local video (a
ClipForge clip, a Blender render, or a MiniMax output), cuts a short preview
with FFmpeg, and never touches accounts, the post queue, or `data/state.json`.
It uses only installed tools. It does not install editors or AI models.

```bash
# Show installed local chat models, which model each task would pick, and tools
python main.py edit-trial --list-models

# Edit one clip with auto model choice and the lighter 720p preview
python main.py edit-trial data/out/yt_xxx/clip_01.mp4 --style punchy --max-seconds 25

# Choose a model yourself, or override one task
python main.py edit-trial clip.mp4 --model qwen2.5-coder:14b
python main.py edit-trial clip.mp4 --task-model caption=auto --task-model edit_plan=qwen2.5-coder:14b

# No model call at all, or full 1080p render
python main.py edit-trial clip.mp4 --no-ai --hook "Your own hook"
python main.py edit-trial clip.mp4 --size 1080 --max-seconds 0
```

Results go to `data/trial_edit/<clip>-<time>/trial.mp4`, with the chosen models,
plan, and AI status in `plan.json`. Auto routing sends simple caption/plan work
to the smallest suitable installed model (with thinking off when supported), and
heavy coding work to the coder model. A stopped model or bad JSON falls back to
the style preset, so the preview still renders. Defaults: 720p, 25 seconds,
2 FFmpeg threads. You can also set defaults in `config.json`:

```json
"trial_edit": {
  "size": 720,
  "max_seconds": 25,
  "threads": 2,
  "platform": "youtube_shorts",
  "asset_dirs": ["assets", "data/trial_edit/assets"],
  "smart_cuts": true,
  "scene_snap": true,
  "ai": {"model": "auto", "tasks": {"caption": "auto", "edit_plan": "auto"}}
}
```

### Trial previews in the dashboard

Open the local control room (`http://127.0.0.1:8787`) and use the **Trial
editing** card. It shows the original and the trial preview side by side, the
model and time used, transcript status, and cut/framing details. You can:

- **Render preview**: use a library asset, a ClipForge clip, or paste any local
  video path (Blender or MiniMax output works).
- **Compare installed models**: run every installed chat model on the same clip
  and show both previews and times side by side.
- **Add to low-priority queue**: render one at a time with lower CPU priority
  (`nice 10`). The dashboard starts the worker; the CLI form is
  `python main.py edit-trial-queue`.
- **Approve** or **Delete preview**: approval only marks the preview as kept, and
  delete removes only the trial folder. Neither action posts or changes state.

Put Blender or MiniMax renders in `assets/` or `data/trial_edit/assets/`. The
dashboard refreshes the list every few seconds. Asset folders are configurable
with `trial_edit.asset_dirs`.

### What the trial edit does now

- **Platform templates**: `--platform youtube_shorts|tiktok|reels|youtube_wide`
  set vertical/wide output, safe text positions, hook timing, and a default
  style. `--style` still overrides the look. Override template fields in
  `config.json` under `trial_edit.platforms`.
- **Transcript-aware AI**: the edit plan and hook/caption use the spoken lines.
  It first checks ClipForge's ASR cache, then uses an already cached local
  faster-whisper model on CPU. It never downloads a model. Use
  `--no-transcribe` to skip local speech transcription.
- **Smart cuts**: removes silent gaps and short filler-only lines (`um`, `uh`),
  keeps the speech, and adds short audio fades. `--no-ai` still keeps these cuts.
- **Scene cuts and framing**: snaps trim edges to nearby shot changes when safe,
  then uses the existing face/aspect framing logic (subject crop, fill, or blur
  fit) for vertical output. Wide output uses a 16:9 frame with blurred side bars
  where needed.
- **Cleaner captions**: hooks/captions wrap by platform width and sit inside the
  safe area for Shorts, TikTok, Reels, or wide YouTube.

All of this remains trial-only: `plan.json` always has `"trial": true` and
`"posted": false`.

FFmpeg is the automated trial editor. Blender is detected for manual 3D/sequence
work. Kdenlive, Shotcut, GIMP, Krita, Natron, and DaVinci Resolve are reported if
installed, but this trial does not install or drive them. DaVinci Resolve is
avoided here because its free version is heavy on the GPU.

## Going fully automatic on GitHub (zero cost)

1. Create a **public** repo, push this folder, push one empty branch
   (Actions needs history).
2. Repo → Settings → Secrets → Actions. Add any of these (each poster skips
   itself if unset):
   - TikTok: `TIKTOK_ACCESS_TOKEN` … get a free developer app from
     <https://developers.tiktok.com> → Content Posting API → video.publish scope →
     exchange for a long-lived token, paste into the token env var.
   - YouTube: create a Google Cloud OAuth **Desktop** client, download
     `client_secret.json` → add it as secret `GOOGLE_CLIENT_SECRETS_DATA` after
     base64-ing it. Run `python main.py youtube-auth` locally once, base64 the
     saved `secrets/token_youtube.json`, add as secret `YOUTUBE_TOKEN_DATA`.
     (Free daily quota supports ~6 posts. If Google shows **403: org_internal**,
     the OAuth consent screen is set to Internal — change its audience to External,
     or authorize with an account inside that Workspace.)
   - Instagram Reels: free Graph API token for a creator/business account. Needs
     the finished video at a public HTTPS URL → set `IG_PUBLIC_VIDEOS_BASE_URL`
     (e.g. free Cloudflare R2 static host, or paste the *original* source URL to
     post un-edited).
   - Facebook Page video: `FB_PAGE_ID`, `FB_PAGE_TOKEN` (long-lived) — no public
     URL needed, uploaded as raw bytes.
   - Stock sources: `PEXELS_API_KEY`, `PIXABAY_API_KEY` (free sign-ups).
3. Actions tab → enable workflows. The job runs every 6 h for free on GitHub's
   machines, or trigger manually via workflow_dispatch. `data/state.json` is cached
   between runs, so each scheduled run knows what was already posted instead of
   re-posting the same clips.

Right-click the tray icon for the menu: Open control room · Run pipeline now · Run doctor ·
Post approved now · Collect results · Pause scheduled runs · Quit.

## Results / winners loop (learn from what posted)

`python main.py results` (or the **Collect results** button) pulls free engagement data into `data/state.json`:
- **YouTube**: Data API `videos().list statistics` with the same OAuth as posting. One-time: re-run `python main.py youtube-auth` so the token also gets the read scope.
- **TikTok**: Video Query API with the same access token used for posting.
- Instagram/Facebook: no free metrics endpoint — skipped with a message.

**Read per account, not per platform.** Each clip remembers which account published
it (`posted_account`), and collection queries that account with **its own** token —
YouTube with that channel's token file, TikTok with that page's access token. With
several pages per platform, using the primary token would silently return nothing
for every clip posted by a secondary page, so its views would never arrive.

Because of that, `results` also prints views **per page**:

```
  per page (which account earns the views):
    tiktok/Trailers        1 clip(s)     41,203 views  avg  41,203   3,200 likes
    tiktok/Speed clips     1 clip(s)      8,100 views  avg   8,100     640 likes
```

The dashboard's **What's working** card shows the same table, which is how you
check whether routing a genre to a page was actually the right call.

**Followers / subscribers.** The same collection also reads each account's
audience size — YouTube `channels().list(statistics)` with that channel's token,
TikTok `user/info/?fields=follower_count` with that page's token — and keeps a
small sample series in `state.json` (`_followers`). `results` prints the current
count and the change over the last 7 days; the first reading is a baseline, so
it shows `—` rather than a fake `+0`. Instagram/Facebook have no free follower
endpoint, exactly like their missing view metrics.

For the decision view, `python main.py growth` ranks each platform by
**views/day** (not raw views, which favour old clips), then breaks every platform
into **one row per account, with the page name you set in the dashboard** — so
`DailySync` and `Speed clips` are never averaged into a single "YouTube" number.
Accounts with no posts yet still appear (a zero is information), a platform row
is only the sum of its pages, and each page carries its own follower count and
growth. Each account line also carries that page's own best opener and source
(pooled hook advice can mix audiences), a page on a switched-off platform is
marked `[off]` instead of looking live, and the report ends with what to cut
next:

```bash
python main.py growth            # read-only, no network
python main.py growth --refresh  # collect views + followers first
python main.py growth --days 30 --json
```

The same report carries the **copy A/B** evidence: every measured title with its
platform, variant, post count and views/day, plus a **winner** line only where a
title has 3+ posts and leads the next one by 25% — the same bar the publisher
uses before it stops splitting reach on a clip. So "which title works" is
answered by the read-only command, not only by `results` after a network round.

Recommendations only repeat what the numbers support: a hook needs 2+ measured
posts, a "best posting hour" needs 8+ measured posts across 3+ distinct hours,
and each claim prints its sample size. The dashboard's **Growth** card shows the
same per-page table, copy A/B rows and recommendations live, and `results` prints
each A/B row with the measured title.

The dashboard then ranks clips by views (⭐ top performer) and any viewed clip gets a ⏭
**winners-loop** button that cuts *more highlights from that winning source*. A re-clip
renders into its own folder (the posted preview files are left alone), and a highlight that
is the same picture as one already published is skipped rather than queued as a blocked
duplicate. Metrics also refresh automatically after every `once` run (and after every post). Clips whose files were
cleaned up after posting stay in the list with their metrics, marked **expired**.

## Who publishes: you, or the pipeline (`post.mode`)

A rendered clip only goes public through one of two reviewed paths. Pick one in
**Pipeline settings → publishing** (or `"post": {"mode": "..."}`):

- **`manual`** (default, and what to run first) — nothing publishes until you hit ✅ on a
  clip in the dashboard, then **Post approved now**. You see every clip before it exists
  on your page.
- **`auto`** — the scheduled run publishes on its own, but every clip must first pass the
  pre-publish quality gate: sane duration, audio present and audible, not mostly black,
  not a near-duplicate of something you already published, no blocked words in the title.
  A clip the gate blocks stays queued with the reason and a **Post anyway** override.

Automatic mode also has an optional **review window** (`post.review_minutes`, default 30,
set in Pipeline settings as *review min*). A fresh clip sits in the queue that long before
it may publish itself — long enough to look at it and either ✅ it (post now) or 🗑 delete it
(skip). Set it to `0` and clips go out as soon as the gate passes them: the gate still
reviews every clip, you just stop being the second reviewer.

**YouTube draft uploads**: set `post.youtube.privacy` to `private` (`public` / `unlisted` /
`private`, also in Pipeline settings as *yt*). A `private` upload lands in your Studio as a
draft only you can see, so an automatic run can do the uploading and you press publish —
the lowest-risk setting for a new channel. Drafts earn nothing until you publish them.

Both modes are reviewed — manual by you per clip, automatic by the gate per clip. There is
one combination that would leave automatic publishing with no review at all, `mode: auto`
with `quality.enabled: false`, and it is refused: the pass falls back to waiting for your ✅,
logs why, and `doctor` flags it.

`"post": {"approve": true}` still works as a legacy spelling of `mode: "manual"`; writing
the mode in the dashboard replaces it.

## Finding its own sources (`sources.discover`)

You do not have to paste a URL every day, and you do not have to accept whatever a
search returns either. With `sources.discover.enabled` on (dashboard: **self-source**),
each run searches YouTube for the genres you configured and adds footage you may actually
reuse:

- the search is restricted to the Creative Commons filter, **and** each candidate's
  licence is read from its own metadata — only Creative Commons / public domain is
  accepted; an unreadable licence is skipped, never assumed;
- accepted videos carry the uploader in `source_name`, so `caption.credit` prints
  `via CC · <uploader>`;
- discoveries are **per run** (`clipforge/discover.py` merges them into a copy of the
  config), so a lucky find never silently becomes a permanent source;
- ids already used are remembered in state, so the same video is not re-clipped.

```json
"discover": {
  "enabled": true, "per_run": 2, "per_genre": 1, "require_cc": true,
  "queries": {"movie": ["public domain full movie"], "ted": ["creative commons talk"]}
}
```

**Discovery follows the trends too.** With `discover.use_trends` on (default), a run
adds the queries from the latest scan — top `trend_topics` ideas, only while the
report is younger than `trend_max_age_h` hours (12 by default). No model call happens
inside a pipeline run: it reuses the file the scan already wrote, and the Creative
Commons check runs on every result, so a trending topic can add searches but never
bypass the licence gate.

```json
"discover": {"enabled": true, "use_trends": true, "trend_topics": 2,
             "trend_max_age_h": 12}
```

`require_cc: false` is refused by `doctor` as a compliance risk, and the dashboard has no
way to set it. **Pasting a specific video still works** and is unaffected: dashboard
*Paste a URL* or `python main.py pull <url>` cuts that one video on demand.

## What is trending (`main.py trends`)

A local model cannot know what is trending today — it only knows its training
data. So this command fetches signals that are current, then lets the model judge
only those:

```bash
python main.py trends               # Google Trends + Reddit + YouTube's chart
python main.py trends --geo GB --limit 8
python main.py trends --search      # ...and how much reusable footage each idea has
python main.py trends --add 2       # ...and save idea 2 as a repeating ytsearch source
```

- **Google Trends** daily RSS needs no key. **Reddit**'s anonymous JSON feed is
  refused (HTTP 403) from most datacenter hosts; the scan then tries Reddit's
  public Atom feed (`/r/all/hot/.rss`), which needs no app and often survives the
  same block. If both are refused, add a free *web app* from
  reddit.com/prefs/apps as `reddit.client_id` / `reddit.client_secret` and the scan
  uses the authenticated API instead — the same hot list, not blocked that way.
- **YouTube's most-popular chart** uses the OAuth you already post with. It asks
each connected channel in turn, so a revoked primary token no longer hides the
chart while another connected channel still works; with none connected it is
skipped with a message (never by opening an OAuth window mid-scan).

The headlines go to the model under the `trends` task (so it auto-picks and can be
pinned like ranking), which returns `{topic, genre, queries, why}`. If it cannot
answer — stopped Ollama, thinking-only reply, junk JSON — the top signals are shown
as the ideas and the reason is printed; a topic is never invented. Answers are
cached, so the same headlines and model cost one call.

The model's `why` is checked, not trusted: an answer that only echoes the topic
or falls back to filler ("a dramatic moment") is replaced with the headline's own
concrete detail, and dropped when there is no detail to borrow. The angle can
therefore never introduce a fact the headline did not contain — and cached
answers written before that rule are repaired on read, without another call.

**The angle reaches the copy.** When discovery searches a trend idea, the video it
finds carries that idea's `why` as its `trend_angle`, and the AI copy step opens on
it (clipped videos keep it in state, so *Regenerate copy* in the dashboard uses it
too). The angle only shapes the framing — if the transcript does not support it, the
prompt says to drop it and describe what actually happens.

**A trend is not a licence.** `--search` runs one Creative-Commons-filtered search
per idea and prints how many candidates exist — often `none` for a blockbuster
topic, because its popular uploads are standard-licence. Those counts are cached
for six hours, so rescanning the same headlines does not repeat the searches. Turning an idea into clips
uses the existing routes: paste a URL you have rights to (dashboard, or
`python main.py pull "<url>" --genre celebrity`), or add a `ytsearch5:<query>`
source. `--add N` writes that source for you (idea N, `every: 24`), the same entry
the card's **+ source** button creates — config comments are kept, and an existing
source is not added twice. Only `sources.discover` re-reads each licence; a
whitelist entry is your own permission claim, so a `ytsearch` source is not
licence-checked.

**It is a card too.** *Trending now* in the dashboard shows the same scan with one
click: **Scan now** runs it in the background (the jobs card can stop it), each idea
carries its genre and how much reusable footage exists, and **+ source** adds that
idea's query as a `ytsearch5:` source with `every: 24` (a row already in your
sources says **source** instead). Ideas that were not in the previous scan carry a
**new** badge, so a second look shows what changed. The card also says whether the
ideas came from the model (and which one) or are raw signals because it could not
answer. Single-word Google spikes
("white", "mirror") are dropped before the model, and the model is told which
genres this pipeline actually posts so it suggests ideas you can use instead of
generic news.

## Poll pacing

`fetch.poll_every_h` (or per-whitelist-entry `"every": 6`) spaces out channel checks; state
remembers the last poll time per source across restarts.

## Clip thumbnails

Every rendered clip gets a poster frame (auto-grabbed ~35% in) shown in the dashboard queue.

## Highlight mode (one video → its best clips)

Turns ONE video into multiple virality-ranked clips — pure regex heuristics, no LLM, no API keys:

```bash
python main.py highlight "https://youtube.com/watch?v=VIDEO_ID"   # or a local .mp4
python main.py highlight clip.mp4 --max-clips 3 --min-score 2
```

Windows the transcript on sentence boundaries, scores each 62–95 s window (question openers, strong phrases, emotion words, laughter markers, speech-pace spikes, `!` density), and cuts the top ones to **1080×1920** center-crop mp4s with white/black-outline captions burned in via `drawtext` (bottom third). Prints a per-clip summary with durations + scores.

Requires `pip install -r requirements-subtitles.txt` (faster-whisper tiny/int8, ~500 MB peak RAM; first run downloads the ≈75 MB model once). Windows users: install ffmpeg with `winget install Gyan.FFmpeg`.

### Choosing the transcript model (`edit.whisper`)

The words are found by faster-whisper, and a word it hears wrong is a moment scored
wrongly. The default is `base` (`edit.whisper.model`); `tiny`, `small`, `medium` and
`large-v3` are the other sizes.

How fast a size runs is a property of **your** machine, not of the model name, so
ClipForge measures it instead of quoting a spec sheet:

```bash
python main.py bench                 # times tiny/base/small on a 20 s sample you already downloaded
python main.py bench --models base,small --seconds 30
python main.py doctor --measure      # refresh the measurement, then check the whole config
```

The sample is cut from a source in `data/raw` (or a finished clip in `data/out`) and
the result lands in `data/asr_bench.json`, so it is measured once and reused. Doctor
prints the measured throughput next to the model and shapes its advice from those
numbers — including when the configured model is slower than realtime on this box
(transcribing then costs more than the source's own length). For reference, on the
4-core machine this was built on, `base` measured about **2x realtime** and `small`
about **0.5x**; `medium`/`large-v3` are GPU territory.

A laugh track, a crowd or a score buries the dialogue, so those genres can spend a
bigger model while clean speech keeps the cheap one:

```json
"edit": {
  "whisper": {
    "model": "base",
    "by_genre": {"sitcom": "small", "sports": "base"}
  }
}
```

Only a source in that genre pays for the bigger model; genres left out inherit
`model`. The older `sitcom_model` knob still works, and `by_genre` wins when both set
sitcom. Transcripts are cached per source **and per model** in `data/out/asr_cache/`,
so a model change re-transcribes once and every later run of that source is free.

When a transcript has already been made with the wrong model, re-hear that one
source without touching anything else:

```bash
python main.py transcribe data/raw/yt_abc.mp4 --model small
python main.py transcribe yt_abc.mp4 --genre sitcom    # use the genre's configured pick
```

or use the **re-transcribe** control under the dashboard's Highlight picking card
(source + model). Either way it writes the cache entry the next run reads, so the
better transcript costs nothing extra from then on. While a pass is running the card
disables the picker and links its log, so a long model is visibly working rather
than looking ignored.

`python main.py doctor` suggests models only for genres your whitelist actually
contains: it flags a loud genre still on too small a model (and says what the mix
does to the words), points out a per-genre pick that no source uses, and — once you
have run `bench` — quotes this machine's measured speed in that advice.

## AI re-ranking of the moments (optional)

The heuristic scorer reads wording, pace and loudness but cannot tell a setup from a
payoff. Enable the `ai` block and an OpenAI-compatible chat model re-ranks the top
candidates the heuristics already found — one short request, at most 24 moments,
600 characters each:

```json
"ai": {
  "enabled": true,
  "base_url": "https://api.groq.com/openai/v1",
  "model": "openai/gpt-oss-120b",
  "key_env": "AI_API_KEY",
  "weight": 1.5
}
```

This is an **adjustment, never a replacement**: the model can only reorder existing
candidates, and no key, no network, or a malformed answer leaves the heuristic order
untouched — a batch never depends on an API being up. Any OpenAI-compatible endpoint
works (OpenAI, Groq, OpenRouter, Gemini's compatibility layer, a local Ollama or LM
Studio).

The dashboard's AI card sets the provider, endpoint, model and key in one place, so
switching provider cannot leave a new host paired with an old model. The **model**
field is a dropdown of what actually exists — no model names to remember: it asks
the endpoint which models it serves (`/models`, or `/api/tags` on a bare Ollama) and
shows sizes and context where known. For a local Ollama it also asks `/api/show`
what each model can do: reasoning (“thinking”) models are marked **thinks** and
sorted last, because they spend their answer budget on hidden reasoning and often
return no scores at all — fine for chat, wrong tool for ranking. If Ollama's server
is stopped, it falls back to `ollama list`, which still reads the models installed
on this machine; a ↻ button
re-asks after you pull a new one. Only when neither answers does it offer a
text field. The same list is available from the terminal:

```bash
python main.py models     # installed models, sizes, context, and which ones think
``` A local endpoint (Ollama, llama.cpp, LM Studio) needs no key at all,
and a configured model that is not in the list is shown as “(not listed)” rather
than silently kept. A **test** button sends two throwaway lines to the selected
model and reports how long it took (or the exact reason it failed — timeout, 404,
rejected key), so a new pick is proven before a run depends on it.
`python main.py doctor` live-checks the endpoint, warns when the model a task will
actually use is not installed (listing what is, and which of those think), warns
when that model is itself a thinking model, and flags auto-pilot armed while the
master switch is off.

### One local model per task, chosen for you (`auto_model`)

No single model is best at everything, and the name you saved yesterday can be
gone today (`ollama rm`) — the run then silently falls back to the heuristics.
For a local endpoint the AI card has an **auto-pick for each task** toggle:

```json
"ai": {
  "enabled": true,
  "base_url": "http://127.0.0.1:11434/v1",
  "auto_model": true,
  "model": "phi4-mini:latest",
  "tasks": {"rank": "llama3.2:1b"}
}
```

`model` is used when auto is off, for a cloud endpoint, or when nothing installed
fits; `tasks` is optional and pins one task without turning auto off. Clip
durations in the results are measured after the cut, not copied from the pre-cut
window.

The task decides what “best” means. **Moment ranking** needs strict JSON from a
short answer, so auto-pick skips thinking models (they often answer with hidden
reasoning and no scores), requires a completion model with room for the actual
prompt (24 moments is ~15k characters, so a 4k window is too tight), and among
those prefers the most capable one. That is how the pipeline picks `phi4-mini` on
a machine where `qwen3:8b` was never installed instead of failing silently.
**Translation** prefers a known multilingual family (Qwen, Gemma, Mistral, Aya…)
over a slightly larger English-centric model when nothing has been measured.

Measured choices beat guesses. After `models --compare` the winner for that task
is saved in `data/model_compare.json`, and each task's auto-pick prefers it for the
next 30 days — so a model that actually produced good scores, valid copy or a
usable topic list is chosen over the merely largest one. This is what makes the
per-task picks genuinely differ rather than every task landing on the same model.

- **Auto on** — each task gets its own pick, shown per task in the AI card and by
  `python main.py models` (`>` marks the auto pick, `*` the configured model, `+` a
  pin). The **test** button proves the auto pick, not a stale name.
- **Auto off** — the model you select (or `ai.model`) is used, exactly as before.
- **A pin always wins** — `tasks.rank` beats the toggle, so one task can be fixed
  while the rest stay automatic. `tasks.rank: "auto"` auto-picks that task even
  with the global toggle off.
- **Cloud endpoints are never auto-switched** — picking from their catalogue could
  choose an expensive model, so the model you picked is kept.
- If nothing installed fits (for example every local model thinks), the configured
  model is still used, the dashboard shows the reason, and `doctor` warns instead
  of pretending the ranking is working. Picks are cached for a minute, so a run
  with several sources asks Ollama once.

The automatic choice is also written into `impact.jsonl` (`ai.auto`) with the model
that actually scored the moments, so a run log tells you which local model made the
cut rather than only what was configured.

**Pins in the dashboard.** Under the auto toggle, each task has a small selector.
Leave it on the first option to inherit the configured/auto choice, pick **best
installed fit** to auto-pick just that task, or pick a model to pin it. A pin beats
the global toggle and is saved to `ai.tasks`, so ranking can stay automatic while
editing uses a smaller, faster model (or the reverse).

### Which local model is actually good at this?

```bash
python main.py models --compare
```

This sends the same six moments to every installed completion model that does not
think, and compares speed, score spread and whether the intended standout moment
came out on top. A model that gives everything the same score (or no valid JSON) is
marked **flat/unreliable** — it may chat well and still be wrong for ranking.
`--task copy`, `--task edit`, `--task trends` and `--task translate` run the same
idea against those tasks instead. Verdicts are saved to `data/model_compare.json`
and feed auto-pick; a failed or flat model is never chosen from them. Translation
must actually change the fixed copy, and the comparison caps each model at three
minutes so one hung model cannot stall the run. The comparison always uses the
local endpoint and never spends cloud credits.

Use `--task copy` to compare actual post-copy JSON, or `--task edit` to compare
legal edit plans. The dashboard AI card has the same **cmp rank / cmp copy / cmp
edit** buttons.

### Optional AI edit pass (`edit.ai_edit`)

Ranking decides *which* moments; the edit pass decides *how the chosen clip reads*.
Turn on **AI edit pass (caption/hook + trim filler)** in the dashboard AI card
(local endpoints only):

```json
"edit": {
  "ai_edit": {"enabled": true}
}
```

For each chosen clip the model gets that clip's numbered transcript and returns
strict JSON: a clearer on-screen caption, a context-aware hook (voiced with the
normal TTS path), and which sentences to keep. Dropped filler becomes a jump cut
through the existing kinetic path; the clip window itself never moves. The edit
uses the same endpoint and the `edit` task, so it can auto-pick or be pinned to a
different model than ranking.

It is one extra call per clip, so it is slower. Robustness matches ranking: a
stopped model, a thinking-only answer, a missing opening sentence or a plan that
drops more than half the clip is rejected, and that clip is rendered exactly as it
would have been. `impact.jsonl` records `ai_edit` (clips and model), and each clip's
result carries its plan.

Short clips use the same plan when captions are enabled: the SRT gives timed
lines, the plan can rewrite the caption/hook and drop filler through the kinetic
jump-cut path, and the normal edit is used if the plan fails.

### AI post copy (`ai.copy_enabled`)

The caption builder is deterministic but only knows the source title, genre and
series. Turn on **AI post copy (title/description/hashtags)** in the AI card and
each highlight clip also gets one call with its own transcript. Short clips use
their caption transcript when captions are enabled; with captions off there is no
transcript to read, so those keep the deterministic caption:

```json
"ai": {"copy_enabled": true}
```

The model returns strict JSON — a title (max 80), a short description (max 240)
and 3–8 hashtags. The title replaces the heuristic one at posting; hashtags are
preferred over generic filler. YouTube now receives a real description (the AI
description plus the hashtags, with the tags also sent as video tags) instead of
a truncated copy of its title; TikTok/Instagram/Facebook fold the description
into their captions. A second A/B variant with the same title is dropped — two
identical titles are not an A/B test. Invalid answers keep the existing
caption, and it uses the `copy` task so it can auto-pick or be pinned separately
from ranking/editing. It is cached: the same clip transcript, model and prompt
are not paid for twice.

### Review, A/B and localize copy

The **📝** button on any clip opens the copy editor: title, description and
hashtags, the exact caption each enabled platform would receive, and
**Regenerate** for that clip only. Regeneration bypasses the cache and needs the
transcript stored with the clip. Pick a **platform override** to give one network
a different title/description without changing the shared variant; **Use variant**
removes that override. The editor also shows the **A/B evidence** per platform —
posts and views/day for each variant, the current leader and its lead margin, or
why it is still splitting — from the same calculation the publisher uses, so the
title cannot change without you seeing the reason first. A second line aggregates
the same variants **across clips**, because one clip publishes at most one
variant per platform and can never reach the 3-post threshold on its own.

A/B starts as a stable per-platform hash, so both titles get exposure. Once one
title has at least 3 posts on that platform and leads the other by 25% in
views/day, the publisher uses the proven title there instead of splitting reach.
Each posted title is recorded with the variant, so regenerating copy starts a
fresh test rather than crediting old views to new text; the dashboard's A/B table
shows the title each row measured.

Set **A/B copy** to 2 to generate a second variant. Each platform gets a stable
variant, so retries do not flip titles; after **Collect results**, the **What's
working** card and `python main.py results` show views/day per variant and
platform. This is evidence, not an automatic winner-takes-all switch.

Set **translate copy to** (for example `Spanish`) to localize generated titles and
descriptions at posting. Hashtags stay as written. On-screen captions remain in
the source language.

### Ranking with your own results

Hook selection already learns from views. Ranking can now use a short,
evidence-only brief too: top sources, genres and hooks by views/day, but only
after at least three measured posts and only for groups with two or more posts.
It is appended to the ranking prompt as context (“use only to break close
calls”), not used as a hard score override, so a lucky clip cannot permanently
bias the heuristics. The brief is built from `state.json` and costs no network
call.

### Cached AI answers

Ranking, editing and post copy cache successful answers in
`data/ai_cache.json`, keyed by task, endpoint, model, prompt version and every
input (including the performance brief). Re-running a source or re-clipping a
winner reuses the answer; changing the model, endpoint or prompt misses cleanly.
Invalid or failed answers are never cached. The AI card shows how many answers
are cached and has a **clear** button when you want fresh copy for the same
inputs.

### What ranking and caching did — the Highlight picking card

Every highlight run appends one line to `data/out/impact.jsonl` (last 40 kept): the
transcript model, cache hit or miss, line count, how many moments the model scored,
how many changed place (and whether the new best came from a heuristic), plus the
clip count. The dashboard's **Highlight picking** card shows a **ranking trend** (one bar per
run: how much of the candidate list the model reordered, solid when the transcript
was new and faint when it came from the cache), the last six runs newest first, how
many transcripts are cached, and the **re-transcribe** control for any downloaded
source. That is how you tell “the model agreed with the heuristics” from “the model
was off or had no key” without re-reading the run log.

## Hook voiceover + retention text (default ON)

Every finished clip gets attention devices typical of high-retention clipping pages:
- a **voiceover hook** spoken off the free edge-tts neural voices (no key needed), e.g.
  `"You won't guess what IShowSpeed just did…"` — the subject word is picked from the
  clip's title/opening sentence (prefer in-frame proper nouns)
- the **hook text** burned large at the top of the frame for the whole clip
- a subtle **`watch till the end`** retention line bottom-left

Original audio is ducked to 80%, VO played at 120%. All in `config.json` → `"hook"`:
```json
{
  "hook": {
    "enabled": true,
    "voices": ["en-US-ChristopherNeural", "en-US-AriaNeural"],  // rotated per clip
    "retention_text": "watch till the end",
    "templates": ["You won't guess what {about} just did…", ...],
    "genre_templates": {                 // optional per-genre pools (auto/ted/sitcom/action)
      "sitcom": ["Wait for the punchline…", ...]
    }
  }
}
```
`{about}` is filled with the clip's subject word; verb-shaped templates are skipped
for awkward multi-word fills. **Hooks do not repeat:** each line used is remembered in
state (last 30) and skipped until the pool has cycled, and the voice list is rotated so
consecutive clips do not sound identical. If edge-tts (needs internet) fails, the clip
still posts without the VO rather than crashing the run.

## Long-video videos are handled automatically

A whitelisted upload longer than `max_source_duration_seconds` is never posted raw:
Whisper transcribes it, the heuristic scorer finds its best 62–95 s windows
(`long_video_highlights` in config.json — default top 2 per video;
`min_clip_seconds` / `max_clip_seconds` set the window, and 62 s is the default
because TikTok's Creator Rewards Program only pays for videos over a minute), cuts them to
1080×1920 with captions, and queues those for the autoposters. Set
`"enabled": false` to skip long videos entirely.

## Genres, formats and libraries: tell it WHAT you're posting, and where it came from

Each source is an object describing the footage and how to use it, so a licensed
library (a studio catalogue, or a site you have permission from) becomes a list of
entries — one per film, playlist or series:

```json
"whitelist": [
  "https://www.youtube.com/@SomePodcast",                  // defaults: auto genre, normal clips
  { "url": "https://youtube.com/watch?v=TALK_ID", "genre": "ted" },
  { "url": "https://youtube.com/watch?v=SITCOM_S1E1", "genre": "sitcom" },
  { "url": "https://streamex.example/film/blockbuster",   // a full movie you may use
    "genre": "action", "content_type": "promo", "source_name": "Streamex" },
  { "url": "https://streamex.example/series/corner-office",
    "genre": "sitcom", "content_type": "episode", "series": "Corner Office",
    "source_name": "Streamex", "pick": "random", "every": 24 },
  { "url": "https://streamex.example/film/classic",
    "genre": "movie", "content_type": "full", "source_name": "Streamex" }
]
```

All five fields appear as columns in the dashboard's **Sources** table (genre /
format / series / library / pick), so nothing here needs hand-editing a file.

**Check a link before you add it:**

```bash
python main.py check-source "https://www.youtube.com/@TED" --genre ted --source TED
```

```
YES — the downloader can read it.
  channel:      listed its tabs (Videos/Live/Shorts) — checked the Videos tab
  title:        TED
  catalogue:    5 item(s) visible — first: “Why We Should Design Cities Like Disney” 16:27
  item length:  9:05 – 16:27

Add this to config.json → sources.whitelist:
  {"url": "https://www.youtube.com/@TED", "genre": "ted", "content_type": "clip"}

Pages that would accept clips from it:
  ✓ tiktok/Trailers
```

It extracts metadata only — nothing is downloaded or changed. It tells you whether
the site is readable at all (a library that needs a login will fail here), whether
the link is one video or a catalogue, how long the items are, the exact JSON entry
to paste, and which of your pages would accept the result. If no page accepts it,
it says so and why, before a single clip is cut.

- **`content_type`** — how the download is used:
  - `clip` (default) — find the best 62–95 s moment and cut it vertically.
  - `promo` — a 15–25 s teaser: 3 cuts spread across the runtime, a hook line, a
    trailer voice-over, and a big **“COMING THIS MONDAY”** card (texts rotate
    from `formats.promo.ctas`).
  - `recap` — a 40–60 s montage of 7 strong beats across the whole film/episode.
  - `full` — publish the entire upload as-is (watermark only, no reframe).
  - `episode` — one whole episode per run, the same way.
- **`genre`** — `auto | movie | series | ted | sitcom | action | comedy | sports |
  news | celebrity`. Biases the moment-finder (laughter anchors for sitcoms,
  scene-cut density for action, insight words for talks) **and** selects the hook
  voice-over pack, and is what accounts route on.
  - `celebrity` — streamer/creator/interview clips. Its hook pack names the
    person from the title, e.g. *“You would not believe what iShowSpeed just
    did…”* (camelCase names like `iShowSpeed`/`IShowSpeed` are recognised).
    Clips are **scored on reaction, not narration**: reaction language ("no way",
    "bro, did you see that", "clip that", "are you serious"), shouty punctuation
    and short punchy delivery earn points, while intro/plug talk ("welcome
    back", "like and subscribe", "sponsor links", "in today's video") loses
    them. Loudness is deliberately *not* used — a shouted plug looks exactly
    like a reaction — so the words decide.
  - `news` — events and “what is going on in …” explainers, with a neutral
    news pack: *“You won't believe what just happened in France…”*, *“The part
    the headlines left out…”*. **News clips are also scored differently:** a
    window gains points for currentness ("confirmed", "today", "breaking"),
    named institutions (police, court, government, election…), hard numbers
    ("three arrests", "12,000", "3.5%", "thousands") and attributed speech
    ("officials said"), and loses points for channel business ("like and
    subscribe", "welcome back", "thanks for watching"). Caps prevent one repeated
    phrase from dominating, so a report outranks chatter instead of the longest
    shout. Both packs live in `config.json → hook.genre_templates`, so you can
    rewrite every line.
- **`series`** — a label (“Corner Office”, “Season 2”) carried by every clip so a
  page can be limited to one show.
- **`source_name`** — the library/studio the footage came from. It is written
  into the caption through `caption.credit` (default `via {source}` → “via
  Streamex”) so licensed content is always credited.
- **`pick`** — `latest` (newest uploads — creator channels) or `random` (a
  different **unseen** video each run, drawn from up to 200 entries). `random` is
  what makes a 200-episode catalogue keep producing new episodes instead of
  replaying episode one, and already-posted episodes are never re-picked.
- **`every`** — minimum hours between polls of that source (e.g. 24 for a
  catalogue you only want to touch once a day).

Sources are also polled **round-robin**: with several genres/series listed, one
big playlist can no longer fill the whole run and starve the rest.

**One film, several formats.** List the same URL more than once with a different
`content_type` and each gets its own clip — a `promo` teaser, a `recap` montage
and the `full` upload from one licensed movie:

```json
{ "url": "https://archive.org/details/CarnivalofSouls", "genre": "movie", "content_type": "promo" },
{ "url": "https://archive.org/details/CarnivalofSouls", "genre": "movie", "content_type": "recap" }
```

(The format is part of each clip's state key, so they are not mistaken for a
re-run of the same thing.) `full` re-encodes the whole film, so it is the heaviest
job in the system — arm it on a channel that actually takes long uploads.

## Routing: which page posts what

Every account (up to 10 per platform) can carry an **accepts** rule with three
optional filters — `types`, `genres`, `series` — edited per account in the
**Channels** card (“only formats / only genres / only series”). An empty filter
means *any*.

| Account | Accepts | Result |
| --- | --- | --- |
| `Trailers` (TikTok) | types: `promo`, genres: `movie` | posts coming-soon teasers only |
| `Sitcom clips` (TikTok) | types: `clip`, genres: `sitcom` | posts sitcom highlights only |
| `Full movies` (YouTube) | types: `full` | the whole licensed film, nothing else |
| `Corner Office` (Instagram) | series: `Corner Office` | every episode/clip of that one show |
| `Speed clips` (TikTok) | genres: `celebrity`, sources: `iShowSpeed` | only that creator's reaction clips |
| `World now` (Facebook) | genres: `news`, sources: `France24` | only that outlet's news clips |

The fourth filter, **`sources`** (“only from” in the dashboard), matches the
source's `source_name` — so a page can belong to one creator, one studio, or one
licensed library. Four filters combine: a page has to match **all** of them, and
any filter left empty means *any*.

A useful consequence: each page effectively has its own content type. One page
posts movie promos, another sitcom clips, another full films, another recap
montages, another one celebrity reactions, another news. They all run from the
same pipeline in the same pass, and `python main.py doctor` prints every page and
warns if a page's filter can never be satisfied by any source ("Recaps can never
post: types recap — no source produces that"), which is the usual reason a page
silently goes quiet.

Accounts that do not accept a clip are skipped entirely (they never even count as
a candidate). Among the pages that **do** accept it, the **most specific one
wins** — a page with filters set always beats a catch-all page, so a leftover
"Primary" that accepts everything becomes a fallback instead of stealing half of
every lane. If the specific page is at its daily cap, the clip falls back. Pages
with equally specific filters share the load by fewest-posts-today.

- **`auto` (default)** — transcript scoring + a light laughter bonus.
- **`ted`** — insight/storytelling marker words score higher ("", "the truth is",
  "story", "realize"…).
- **`sitcom`** — finds the *funny moments* by detecting audience laughter bursts
  in the audio itself (adaptive RMS-spike analysis) and anchoring every joke
  window just before each laugh.
- **`action`** — scene-cut density via ffmpeg scene detection; the busiest
  stretches of trailers/fights/sports win.
- **`full_episode: true`** — skips clipping entirely and posts the whole upload
  untouched (watermark only, no vertical reframe) for platforms that take long
  uploads.

Any URL yt-dlp supports works (hundreds of sites). You remain responsible for
rights per the copyright notice above; the whitelist stays under your control.

## Desktop tray app

```bash
pip install -r requirements-tray.txt    # pystray + pillow (one time)
python main.py tray                     # tray icon + dashboard on :8787
python main.py tray --every 6           # also auto-run the pipeline every 6 h
```

Puts a ClipForge icon in your system tray: right-click for **Open control room**,
**Run pipeline now**, **Run doctor**, **Pause scheduled runs**, **Quit**. Runs on
boot like any app if you add it to your desktop's startup entries.

## Richer edits (all optional, all in `config.json` under `edit`)

- **Background music**: set `"music": {"path": "song.mp3", "volume": 0.15}` — loops
  under the video + voiceover in both edit paths. Any mp3/wav you have rights to.
- **Karaoke captions**: set `"karaoke": {"enabled": true}` on highlight clips —
  word-by-word captions fill in time with the speech (the top-retention style).
  Uses Whisper word timestamps on the same tiny model; falls back to plain
  captions when no word timings exist.

## Control room (glass dashboard)

```bash
python main.py serve            # http://127.0.0.1:8787
python main.py serve --every 6  # ...and auto-run the pipeline every 6 h
```

The **Scheduler** card turns auto-pilot on/off and changes the interval live; the value
is saved to `config.json` → `schedule.every_h` so it survives restarts (`0` = off, and
`--every` still wins for the current session — including `serve --every 0`, which
turns a saved schedule off for that run). **Pause** is saved as
`schedule.paused` too, so restarting the dashboard no longer quietly resumes an
auto-pilot you stopped; turning the master switch back on does not override it
either — only **Resume** clears it.

The **master switch at the top right** stops the whole system: no scheduled pipeline
runs and no publishing, with **Run once now** and **Post approved now** disabled while
it is off. The state is saved as `config.json` → `system.enabled`, so a restart does
not quietly un-pause it. Buttons that only inspect or fix things (**Run doctor**,
**Collect results**) keep working, so the off switch never locks you out of the tool
that gets you unstuck.

A zero-dependency dark-glassmorphism dashboard (stdlib `http.server`, no npm):
live queue stats, a **Previews gallery** (click any thumbnail to stream the
finished vertical with seek support), per-clip posting chips, a **posted today
X/cap** progress counter, config snapshot, a **Highlight picking** card (what the
transcript cache and the optional model ranking did on recent runs), and one-click
**Run once now** / **Run doctor** buttons that stream their output to a rotating
viewable log. While a job runs, the Pipeline card shows it with its elapsed time
and a **⏹ stop** button; past 90 minutes it is marked *looks stuck*. Stop signals
the job's whole process group, so a hung ffmpeg/yt-dlp download is taken down with
it rather than left recording in the background. A job that has still not finished
after `system.max_run_hours` (default **6 h**; `0` disables) is stopped
automatically and the reason is written to its log — the kill switch cannot help
when the thing that hung is the run itself. The jobs card keeps the reason
visible for two hours (`⏹ once — stopped automatically after 6h …`), and it is
saved to `data/stopped.json` so a dashboard restart does not erase it. When
`alerts.webhook_url` is set, an auto-stop also sends one phone alert (rate
limited per job kind), so a run that died at 3 a.m. does not wait for you to
open the dashboard.

The same timer covers runs started from a terminal: `once`, `post`, `results`,
`doctor`, `pull`, `reclip`, `recut`, `transcribe` and `bench` register themselves
in `data/running.json` while they work. The dashboard lists them with a **· CLI**
mark and can stop them the same way, sending SIGTERM to the job and its children
(never to the terminal's shared process group). Each long command also starts a
small guard thread for itself, so `system.max_run_hours` holds on a CI box or an
SSH session with no dashboard at all; the dashboard watchdog adds the stop
reason to the card and can end a run before the limit.

Stop one from any terminal with the same reach — dashboard running or not:

```bash
python main.py stop            # list what is running
python main.py stop once       # stop that job (and its ffmpeg/yt-dlp children)
python main.py stop --all      # stop everything
```

It signals only pids listed in `data/running.json`, so it can never hit an
unrelated process (or itself), and it records *stopped by you* in the job's
log, the jobs card and `data/stopped.json`, exactly like the dashboard button.

**Is the dashboard alive?** It writes `data/heartbeat.json` every 30 s, and
`python main.py status` reads that stamp: a live dashboard shows
`dashboard    running (pid …, last beat 4s ago)`, a dead or missing one shows
`NOT RUNNING — nothing auto-runs` (the scheduler, auto-stop watchdog and review
approvals all live in it). The same check runs unattended:

```bash
python main.py healthcheck           # exit 0 = alive, 1 = down
python main.py healthcheck --no-alert  # report only
```

A beat older than five minutes counts as down, and it sends one alert
(`dashboard-down`, at most once per 6 h) when `alerts.webhook_url` is set — so
a dashboard that stays down is one phone message, not silence. `service install`
on Linux also installs `clipforge-health.timer` to run this every five minutes.
The dashboard's **System health** card shows the same thing: the live beat plus
the last few checks (✓ alive, ⚠ down — and whether an alert went out), so a
dashboard that died and restarted twice overnight is visible without the
journal.

On macOS and Windows `service install` keeps the dashboard alive but does not
schedule the check (there is no per-user timer to reuse), so add one line:

```bash
# macOS — every 5 minutes; -/dev/null keeps a failed check from mailing you
*/5 * * * * cd /path/to/clipforge && .venv/bin/python main.py healthcheck >/dev/null 2>&1

# Windows (Task Scheduler, every 5 minutes, from the project folder)
schtasks /create /tn ClipForgeHealth /sc minute /mo 5 /tr "C:\path\to\clipforge\.venv\Scripts\python.exe main.py healthcheck"
```

Both use the same alert key, so cron, the Linux timer and a manual run never
send duplicate messages for one outage.
Run logs auto-rotate past ~400KB. Nothing posts from the UI without tokens —
it runs exactly what the CLI runs.

## Paste a URL, let it pull & edit (manual sourcing)

In the dashboard's Pipeline card, paste any video URL and hit **⬇ Pull & edit**:
it downloads that video immediately, cuts its highlights and queues them for
posting — no whitelist needed.

From the CLI the same pull can be tagged, so the clips land in the right lane and
get the right hook pack instead of the generic one:

```bash
python main.py pull "https://…" --genre celebrity --source iShowSpeed
python main.py pull "https://…" --genre news --series "France briefing"
python main.py pull "https://…" --genre movie --source Streamex --max-clips 4
```

`--genre` sets the hook pack and the pages that may accept the clips, `--series`
lets a page target that show, and `--source` is the library/creator credited in
the caption.

## Manual editing (✂ in the Clips table)

Hit **✂** on any clip for CapCut-style trims from the UI: pick the trim start
and length from the original source, a color grade (*warm / cool / pop / mono /
cinematic*) and toggle the punch-zoom motion. The re-render replaces that
clip's preview in place.

## Captions per platform

`clipforge/caption.py` gives every network its own caption instead of one
shared `title #fyp #Shorts #reels` line:

- **YouTube** — ≤ 90 characters, cleaned title plus `#Shorts` (titles read
  badly with emoji and CTAs, so it gets neither).
- **TikTok** — short line, `#fyp` + 3 rotating niche tags, a CTA and a light
  emoji.
- **Instagram** — longer caption, 8 rotating niche tags, a CTA.
- **Facebook** — one or two sentences, 2 tags, no emoji.

Tags and CTAs rotate per clip but are seeded from the clip key, so a retry
reposts the exact same caption instead of a new random one. Tune it in
`config.json` → `caption`: `enabled` (set false for the old shared line),
`emoji`, `niche_tags`, plus optional `hashtags {tiktok: 5}` and
`max_chars {youtube: 80}` overrides.

## Quality gate (nothing embarrassing goes out)

An unattended pipeline's worst failure is not a crash — it is a silent clip, a
black render, or yesterday's video again. Before anything publishes,
`clipforge/quality.py` inspects the finished file with ffmpeg and blocks it if:

- the duration is outside 5–180 s,
- there is no audio track, or the mean volume is below −45 dB,
- more than half of the clip is detected as black,
- its frame hash is within `quality.duplicate_distance` bits of a clip that is
  **already published** (a 64-bit structural dHash plus a 15-bit average-colour
  signature, so a re-render or a flat title card is caught),
- the title contains one of `quality.block_words`.

Blocked clips stay queued — nothing is deleted. The dashboard's **Needs
attention** card lists each one with the reason and a **Post anyway** button,
which sets a per-clip override. Everything is tunable in `config.json` →
`quality` (`enabled: false` turns the gate off entirely; the same switch is in
Pipeline settings). Verdicts are cached against the file's mtime/size and are
re-checked whenever something new gets published.

## Hook learning loop

Every clip records which hook template opened it. Once `main.py results`
(or the dashboard's **Collect results**) brings views back, `clipforge/learn.py`
ranks the templates by views/day and re-weights the sampler: proven openers get
picked up to **3×** as often, weak ones down to **0.4×**, and lines with no data
yet stay neutral — so the system keeps testing instead of locking onto one hook
forever. The dashboard's **What's working** card shows the ranking, and
`main.py results` prints it in the log.

## When a post fails

Failed posts are recorded per platform with the API's own error message
(`state.post_errors`), cleared automatically on the next success, and surfaced
in **Needs attention** with a one-click **Retry**. Nothing disappears into a log
file.

## Retention & daily caps

- `post.<platform>.max_per_day` (default 3): the **default posts/day for each
  account** on that platform. An individual account can override it in the
  dashboard. 0 = no per-account limit.
- `post.max_per_day` (default 8): at most this many successful posts per day
  **across all accounts combined** — set 5–10 to taste; extras are held for tomorrow.
- **Release pacing** (default on): `post.spacing_minutes` (20) waits at least that
  long after the last post before releasing more, and `post.max_per_run` (3) caps
  how many clips one automatic run may publish. A backlog then trickles out over
  the next runs instead of dropping at once. Both are editable in the dashboard
  Pipeline settings; the manual **Post approved now** button bypasses pacing.
- `post.review_minutes` (default 30, automatic mode only): how long a fresh clip
  waits before it may publish itself, so you can ✅ or 🗑 it first. 0 = no review
  window (the quality gate still checks every clip).
- `post.youtube.privacy` (`public` / `unlisted` / `private`): `private` turns the
  run into an uploader that leaves a draft in Studio for you to publish.
- `storage.keep_hours` (default 24): finished videos stay previewable for a day
  after their last post, then their files are auto-deleted (state + metrics
  history are kept; rows show *expired*).

```bash
python main.py serve --port 9000 --host 0.0.0.0   # expose to your network (auth is NOT included — keep it on localhost on shared machines)
```

## See what would happen first (`plan`)

Before leaving it running for weeks — or after changing pages and sources — ask
for the preview instead of guessing:

```bash
python main.py plan
```

```
[queue] 2 clip(s) waiting — manual publishing is ON, only ✅ clips post
  (1 more rendered clip(s) are waiting for ✅ in the dashboard)
  Blockbuster teaser        [promo · movie · Streamex] -> tiktok/Trailers
  The fax machine scene     [clip · sitcom · Corner Office] -> tiktok: the page that
                            accepts it is not ready (credentials missing or switched off)

[would post] 0 clip(s) on the next automatic run · last post under an hour ago
  · publishing mode: manual — nothing posts until you hit ✅ on a clip in the dashboard
  · release pacing: last post under an hour ago — an automatic run would wait 20 min
  ("Post now" in the dashboard ignores pacing)

[sources] 3 configured
  due now   https://streamex.test/film1   [promo · movie · Streamex] (every 6h) -> tiktok/Trailers
  due now   https://streamex.test/series  [episode · sitcom · Corner Office] (pick random, every 24h)
                                          -> tiktok/Sitcom clips (not ready)

[idle] these would never post with today's config:
  ⚠ tiktok/Recaps: types recap — no source produces that
```

It answers the three questions that actually matter before an unattended run:
which queued clip goes to which page (and *why* one goes nowhere — no page
accepts it, the page is missing credentials, or it is at its daily cap), whether
caps/pacing/approval will hold anything back, and which sources are due to be
polled. It is strictly read-only: no downloads, no renders, no token refreshes,
no posts, and `state.json` is untouched (there is a test asserting exactly that).

The same preview is in the dashboard: **Preview next run** in the Pipeline card
opens the identical text in place, without leaving the page.

## Check yourself before going live

`python main.py doctor` also validates your `config.json` knobs — post cap,
retention window, color-grade name, music path, whitelist and enabled
posters — and flags anything that would silently stall a run. Add `--measure` to
benchmark transcription speed on this machine first (see
[Choosing the transcript model](#choosing-the-transcript-model-editwhisper)).

```bash
python main.py doctor
```

Verifies ffmpeg/yt-dlp/faster-whisper, then live-validates each poster token
(TikTok, YouTube, Instagram, Facebook) against its API. Run it after adding any
new secret. Only missing pieces are shown — nothing crashes on partial setup.

For the YouTube poster also: `pip install -r requirements-posters.txt`.

## Running it yourself, 24/7 (nothing here needs an AI agent)

ClipForge is a plain Python program: once it is set up, nothing depends on this
chat. Pick whichever runner matches your setup.

**0. Two commands that make it permanent** (recommended):

```bash
python main.py serve --detach            # start it in the background, close the terminal
python main.py service install --every 6  # start at login + restart if it dies
python main.py service status             # is it installed? is it running?
python main.py service uninstall          # remove it again
```

`--detach` re-launches the same command in its own session, writes
`data/serve.pid`, logs to `data/serve.log`, and fails loudly (instead of
silently) if the port is taken. `service install` writes a **per-user** login
service — a systemd unit on Linux (`~/.config/systemd/user/clipforge.service`,
logs via `journalctl --user -u clipforge -f`), a launchd agent on macOS, a Task
Scheduler entry on Windows. No root, no background daemon to babysit, and
`uninstall` removes it completely.

Once installed, nothing about *your session* matters: the dashboard and its
auto-pilot are owned by the system's user service manager, not by the terminal
or agent that started them, so closing the terminal, the editor or any AI
session changes nothing. On Linux `install` also runs
`loginctl enable-linger <you>`, so the service comes up at **boot, before
anyone logs in** — `service status` states this explicitly:

```
installed: /home/you/.config/systemd/user/clipforge.service
running: active
starts at login: yes
health check: every 5 min
starts at boot without a login: yes
survives closing the terminal or agent: yes — systemd owns it, not your shell
```

On Linux `install` also writes `clipforge-health.service` + `.timer`, which run
`python main.py healthcheck` every five minutes: if the dashboard stops beating
for five minutes, one webhook alert says so (see **Is the dashboard alive?**
above). `service uninstall` removes the timer with the unit.

If you move the project folder, run `service install` again (the unit records
the absolute interpreter path). `service install` without `--every` keeps the
auto-pilot interval from `config.json`, so a schedule armed in the browser is
still armed after a reboot.

**1. The dashboard with built-in auto-pilot** (simplest — keep the machine awake):

```bash
.venv/bin/python main.py serve --every 6     # dashboard + a run every 6 hours
.venv/bin/python main.py tray --every 6      # same, with a tray icon
```

Auto-pilot settings are also in the Scheduler card and persist in
`config.json → schedule.every_h`, so turning it on in the browser survives a
restart. Run plain, it is a normal process: closing the terminal stops it
(use `--detach` or option 0/2 above to keep it alive).

**2. Leave it running after you log out (Linux, systemd):**

```ini
# ~/.config/systemd/user/clipforge.service
[Unit]
Description=ClipForge dashboard + autopilot
[Service]
WorkingDirectory=/path/to/clipforge
ExecStart=/path/to/clipforge/.venv/bin/python main.py serve
Restart=always
[Install]
WantedBy=default.target
```

```bash
systemctl --user daemon-reload && systemctl --user enable --now clipforge
```

On Windows use Task Scheduler (trigger: *At log on*, action: the `.venv\Scripts\python.exe`
with argument `main.py serve`), on macOS a `launchd` agent does the same. Add
`--every 6` to any of them if you do not want to touch the dashboard.

**3. No always-on machine at all — free GitHub Actions** (best for genuinely
unattended use): the bundled `.github/workflows/clipforge.yml` runs every 6 hours
and needs no server. Set the credentials as repository secrets (see the
curl-free table above) and enable Actions. It is deliberately paranoid, because
a cloud run cannot show you a dashboard:

- **`data/state.json` lives on a `clipforge-state` branch**, not in `actions/cache`.
  Cache is evicted after ~7 idle days, and a pipeline that comes back from a
  quiet week would then re-post everything. The branch is rewritten as a single
  squashed commit each run, so it cannot bloat the repository either.
- **It refuses to run if the branch exists but the file cannot be restored** —
  a loud failure instead of duplicate posts.
- **State is saved even when the job fails halfway** (one clip published, two not),
  so the next run cannot repeat it.
- **Hard post ceiling** (`--max-posts`, default 2 per run) on top of the daily cap,
  and a *Run workflow* button with `max_posts` and `dry_run` inputs.
- **It fails immediately when no posting credential is configured**, instead of
  burning 55 minutes downloading footage it can never publish.

Do not run Actions and the local service at the same time: two copies of
`data/state.json` will publish the same clip twice.

**4. Plain cron** (any Linux/macOS box):

```
0 */6 * * *  cd /path/to/clipforge && ./.venv/bin/python main.py once >> log.txt 2>&1
```

Whichever you choose: `python main.py doctor` is the first thing to run after any
credential change, and the dashboard's **Needs attention** card is where failures
surface.

### The desktop app

A real window instead of a browser tab, and a menu entry so it can be launched
like any other app:

```bash
python main.py desktop            # opens the control room in its own window
python main.py desktop --install  # adds ClipForge to the application menu
```

It is the same control room the browser shows (WebKitGTK via `pywebview`), so
every feature works identically — sources, queue, approvals, scheduler, alerts.
Two details that matter in daily use:

- If the dashboard is already running (the systemd service usually is), the
  window **attaches** to it. It starts no second server and no second scheduler —
  two schedulers would mean two runs fighting over one `state.json`.
- If nothing is running, it starts `main.py serve` itself, waits until it answers,
  and stops it when you close the window. Closing the window never kills the
  service-managed dashboard.

The window needs `pip install -r requirements-desktop.txt` **and** the system
GTK/WebKit stack (`webkit2gtk-4.1`, `gtk3`, `python-gobject`). On Arch with a venv
that means PyGObject has to be visible inside the venv — either create it with
`python -m venv --system-site-packages .venv`, or drop a one-line file
`.venv/lib/python3.X/site-packages/_system_site.pth` containing
`/usr/lib/python3.X/site-packages`. Without it, `desktop` falls back to opening
your browser and says why.

### Reaching the dashboard from your phone — free, no server

The dashboard is already a web app: it is the same page whether you open it on
this machine or from another device. What it is not is *exposed*, because the
machine sits behind NAT and port-forwarding would put an unauthenticated page on
the public internet.

**Same Wi-Fi (no install, no account).** Bind the dashboard to all interfaces
and let the firewall decide who may talk to it:

```bash
python main.py service install --host 0.0.0.0   # or: serve --host 0.0.0.0
sudo ufw allow from 192.168.0.0/16 to any port 8787 proto tcp   # your LAN only
```

Then open `http://<this machine's LAN IP>:8787` on the phone (`ip route get 1.1.1.1`
shows the address). Scope the rule to your subnet, not `ufw allow 8787`, and
remember that any device on that Wi-Fi can control the dashboard — it has no
password. Delete the rule with `sudo ufw delete allow from 192.168.0.0/16 to any port 8787 proto tcp`.

**From anywhere (free, private).** Install [Tailscale](https://tailscale.com)
(free for personal use) on this machine and on the phone, and sign both into the
same account:

1. Start the dashboard on the tailnet address instead of the LAN:

```bash
python main.py serve --host tailscale            # binds to 100.x.y.z, your tailnet only
python main.py service install --host tailscale --every 6   # same, at every login
```

   `--host tailscale` looks the address up for you (`tailscale ip -4`, or a
   `100.64.0.0/10` interface) and refuses with instructions if it is not there.
2. On the phone, open `http://100.x.y.z:8787`. Only devices signed into your own
   tailnet can reach it — that private network *is* the login.

Either way the dashboard is the same one, with the same queue and scheduler —
not a cut-down copy. Only the machine running it has to be awake.

Cost: zero. Trade-off: the machine must be awake — a phone cannot summon a PC
that is switched off. If it is off for days, the free GitHub Actions workflow
(option 3) is the stand-in runner; **do not run both at once**, or the same clip
can be published twice from two different copies of `data/state.json`.

### Running for months without touching it

An untouched pipeline fails slowly: the disk fills, a token expires, a queue
quietly stops moving. Four things keep it alive:

- **Idle guard.** If no enabled page has usable credentials, `once` now stops
  before downloading anything — `no platform can post … skipping fetch/edit`.
  Without it, an armed auto-pilot would render clips every 6 hours that can never
  leave, until the disk is full. `python main.py once --force` builds the queue
  regardless.
- **Watchdog** (hourly, in the service): alerts when clips are waiting but
  nothing has posted for 48 h, when disk is under 2 GB / 5 %, or when a token is
  about to expire. It prints to the journal and, if `alerts.webhook_url` is set,
  sends one message — rate limited to one per key per 6 hours, so a permanently
  broken token cannot spam you.

  The no-cost way to receive them is **ntfy**: install the app on the phone,
  subscribe to a topic, and paste `https://ntfy.sh/<that-topic>` into the
  dashboard's **alerts** field (or `alerts.webhook_url`). Any other endpoint that
  accepts `{"text": ...}` — Discord, Slack, Google Chat, Zapier — also works; the
  payload shape is chosen from the URL. Check it with:

  ```bash
  python main.py alert-test     # sends one real alert now
  ```

  Treat the topic name as the password: anyone who knows it can read and post to
  it on the public ntfy.sh server.
- **Housekeeping, every run:** source downloads that nothing queued needs are
  deleted (`storage.raw_keep_hours`, default 48 h), finished clips are compacted
  in state, and fully-posted files are removed after the preview window. A
  year-long run does not grow without bound. Abandoned download fragments
  (`*.part`, `*.part-Frag*`) older than `storage.partial_keep_hours` (default
  6 h) are deleted too — a dead stream can otherwise leave gigabytes invisible;
  a fragment still being written has a fresh mtime and is left for yt-dlp to
  resume.
- **Token refresh before posting** (`clipforge/tokens.py`): TikTok's ~24 h token
  is renewed from the refresh token automatically; YouTube OAuth refreshes itself.

Check in with `python main.py plan` (what the next run would do),
`python main.py status` (queue, runs — including terminal runs still in
progress — disk and auto-pilot on one screen, no network)
and `journalctl --user -u clipforge -f` (what it actually did). All three are
read-only. `status --json` prints the same numbers for a cron job or script:

```bash
python main.py status
python main.py status --json
```

## Known managed scope

- Instagram posting requires a public URL; TikTok/YouTube/Facebook work fully
  off local files.
- A **channel URL** (`youtube.com/@someone`) is resolved to its *Videos* tab —
yt-dlp actually answers a channel with three tab playlists, and treating those
as clips produced items named “someone - Videos” that could never download. Point
at a single video, a playlist, a channel or a series URL; `check-source` before
you commit to it.
- State lives in `data/state.json` — safe to re-run, never double-posts.
- Results/metrics polling reads **each account that published**, using that
  account's own token. Instagram/Facebook still have no free metrics endpoint,
  so those platforms keep their posts but never get view counts.
