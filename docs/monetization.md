# Staying monetisable: what the platforms actually require

Faceless is fine. What gets a channel demonetised or banned is **unoriginal or
reused content with nothing added**, and (on TikTok) content that is off the
format the reward programme pays for. This file records the rules as they stand
in November 2026, what this pipeline already does about them, and what no code
change can do for you.

Sources are linked at the bottom. Platform rules change; re-check before a big
push.

---

## TikTok

### Creator Rewards Program — the requirements

Per TikTok's own eligibility page and Creator Academy, to *join* you need:

- 18 or older, in an eligible region;
- **10,000 followers**;
- **100,000 video views in the last 30 days**;
- original content that is eligible for rewards.

And for a *video* to earn once you are in:

- it must be **at least 1 minute long**;
- it must be **original, high-quality** content;
- it must be posted **after** you joined;
- it must reach **at least 1,000 qualified For You views**;
- Duets, Stitches, Photo Mode posts and sponsored content do not count.

### The originality rule, in TikTok's words

Community Guidelines, *Integrity and Authenticity* (released 25 Aug 2026,
effective 24 Sep 2026):

> Content is also ineligible for the FYF if it includes unoriginal or reused
> material without anything new.

TikTok's commercial content policy puts it more directly: content is unoriginal
if the user has not added new or creative edits to imported media.

### About "automation tools"

The same guidelines say TikTok strictly prohibits "automation tools, scripts, or
other tricks designed to bypass our systems", with content removal and account
bans as the penalty. Read it carefully: that clause is about **bypassing
TikTok's systems** — fake engagement, evasion, scraping around access controls.
Publishing through TikTok's **official Content Posting API** with a token the
account owner granted is the sanctioned path, not a bypass. KClips only ever
does the latter.

### What this means for a KClips channel specifically

Four real constraints, in order of how much they will hurt:

1. **Clip length vs the 1-minute floor.** Creator Rewards pays nothing for
   videos under 1 minute. Highlight clips are now cut to **62–95 s** by default
   (`long_video_highlights.min_clip_seconds` / `max_clip_seconds`), so the earners
   clear the floor. Lowering those to 30/60 buys short-form reach and gives up
   TikTok payout on those clips — `python main.py doctor` says so when you do.
   `promo` (15–25 s) and `recap` (40–60 s) stay short by design: they are for reach
   and for the channel's identity, not for payout.
2. **The footage has to be yours or licensed, and adding a caption overlay is
   not "adding something new".** Punch-in zoom, karaoke captions and a hook line
   make a clip *better paced*; they do not make someone else's footage yours.
   What survives review is commentary, analysis, a narrative structure, a
   reaction, a transformation — value a viewer could not get from the original.
   This is the one thing that decides monetisation, and it is a content decision,
   not a setting.
3. **Thresholds are volume + reach, not automation.** 10k followers and 100k
   views in 30 days is a distribution problem. Rate caps and pacing help you
   look like a person posting steadily; they do not manufacture reach.
4. **API posting is limited while the app is unaudited.** An unaudited Content
   Posting API app can only post privately — TikTok answers
   `unaudited_client_can_only_post_to_private_accounts`. Public posting needs the
   Content Posting API audit, which is separate from app review. See
   `docs/tiktok-app-review.md`.

---

## YouTube

### Partner Program thresholds

Current (as of November 2026), for a new applicant:

- **1,000 subscribers**, plus **either** 4,000 qualified public watch hours in
  12 months **or** 10 million qualified public Shorts views in 90 days.

A lower entry tier (fan funding, not ad revenue) exists at 500 subscribers +
3 public uploads in 90 days + 3,000 watch hours or 3M Shorts views.

**Announced change, effective 1 February 2027** (YouTube blog, 10 Aug 2026): new
applicants will need 1,000 subscribers plus **either 8,000 qualified watch hours
in 365 days or 20 million qualified Shorts views in 90 days**. If your channel is
starting now and monetisation is the goal, plan against the higher numbers.

### Reused content

YouTube rejects channels for **Reused Content** — content taken from other
sources without meaningful commentary, transformation or educational value — and
since 2025 also for *inauthentic* content (mass-produced or repetitive material
made to look like it came from a person). The test is not whether the pixels
match; it is whether a viewer gets something the original did not provide.

### Shorts specifically

Shorts ad revenue is pooled and shared, so Shorts views are worth far less than
long-form watch time per view. For a clip channel the realistic order is: build
reach on Shorts, then convert attention into long-form or an off-platform offer.
Two million Shorts views is not a business; it is a start.

---

## What this pipeline already enforces

Grounded in the code, not aspiration:

- **A reviewed path for every post** (`clipforge/publishing.py`). `post.mode:
  "manual"` publishes nothing until you ✅ each clip in the dashboard; `auto`
  publishes on schedule but only clips that pass the quality gate. Automatic
  publishing with the gate switched off is refused — it falls back to waiting for
  your ✅ rather than posting unreviewed.
- **An optional human review window in automatic mode** (`post.review_minutes`,
  default 30). A fresh clip waits that long before it may publish itself, so you
  can ✅ it (post now) or 🗑 skip it. `0` = the gate reviews and it goes out — the
  "I don't want to look at every clip" setting.
- **YouTube draft uploads** (`post.youtube.privacy`: public / unlisted / private).
  `private` makes the run an uploader and leaves publishing to you in Studio.
- **Clip length over TikTok's payout floor** (`long_video_highlights`,
  default 62–95 s) and attributed captions for licensed footage.
- **A config audit** (`python main.py doctor` → `[compliance]`) that checks the
  review path, clip length, volume/spacing, the gate, YouTube visibility and
  upload quota, whole-episode sources and missing credits — and states plainly
  that originality is not a setting.
- **A pre-publish quality gate** (`clipforge/quality.py`): duration bounds, audio
  present and above a silence floor, black-frame detection, a perceptual hash
  compared against everything already published (so a re-render of an old upload
  is caught as a duplicate), and a blocklist for titles you would not want on
  your page. Blocked clips stay queued with a reason and an override button.
- **Rate control**: per-account daily caps, a global daily cap, minimum spacing
  between posts, a per-run ceiling, and a hard `--max-posts` in the CI fallback.
  Defaults are 3 posts per account per platform per day.
- **Attribution**: `caption.credit` appends a source credit line to captions when a
  source has a `source_name`, which is what makes licensed footage visibly
  licensed.
- **Self-sourcing that respects licences** (`clipforge/discover.py`): genre
  discovery accepts only Creative Commons / public-domain videos, read from each
  video's own metadata, credits the uploader in the caption, skips anything whose
  licence cannot be read, and never writes a find back into the config. Pasting a
  specific URL still works for the videos you choose yourself.
- **Official APIs only**: TikTok Content Posting API, YouTube Data API, Meta Graph
  API. No scraping of private endpoints, no watermark stripping, no bypass of any
  platform control.

## What no code change can do for you

- **Give you the rights to the footage.** Whatever you point it at, you must be
  allowed to publish. The pipeline's whitelist is a boundary, not a licence.
- **Add the value that makes content original.** Commentary, framing, selection
  with a point of view. That is authored, and it is the whole difference between
  a clip channel that monetises and one that gets rejected.
- **Replace the thresholds.** Reach is earned per account, per niche, per upload.
  `docs/originality-audit.md` reviews the sources currently configured.
- **Guarantee a review outcome.** Appeals are human processes; the best defence is
  a history of original, well-paced posts from sources you can point to.

## Auditing your own setup

`python main.py doctor` prints a `[compliance]` block computed from the live
config — risk / warn / info / ok per rule — so the trade-offs above are visible
instead of implied. The source-by-source originality review of the current
whitelist lives in `docs/originality-audit.md`.

## Practical recommendation

Run `post.mode: "manual"` for the first weeks. It costs you 60 seconds per clip,
keeps the ✅ decision with a human while the account has no history, and gives you
a chance to catch the one bad clip that would otherwise be the reason a review
fails. Switch to `auto` once the queue's contents look like something you would
have chosen yourself — the gate is there to catch the rest.

---

## Sources

- TikTok Creator Rewards eligibility: <https://support.tiktok.com/en/business-and-creator/creator-rewards-program>
- TikTok Creator Academy, Creator Rewards: <https://www.tiktok.com/creator-academy/article/creator-rewards-program>
- TikTok Community Guidelines — Integrity and Authenticity (25 Aug 2026 / effective 24 Sep 2026): <https://www.tiktok.com/safety/en/policies-and-engagement/integrity-authenticity>
- TikTok commercial content policy (definition of unoriginal): <https://seller-us.tiktok.com/university/essay?knowledge_id=6837891779151617&lang=en>
- YouTube Partner Program overview: <https://support.google.com/youtube/answer/72851>
- YouTube blog, YPP changes effective 1 Feb 2027: <https://blog.youtube/news-and-events/youtube-partner-program-updates-2027-new-opportunities-earn/>
- YouTube monetisation policies (reused / inauthentic content): <https://support.google.com/youtube/answer/1311392>
