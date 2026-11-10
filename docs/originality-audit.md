# Originality audit — the sources this repo actually points at

Checked against `config.json` as it stands. Two separate questions, and they have
different answers:

- **Can you legally publish this?** (copyright)
- **Will the platform treat it as original?** (monetisation, reach)

Your sources pass the first comfortably and do not yet pass the second.

## What the whitelist contains

| Source | Type | Genre | Every | Library name |
|---|---|---|---|---|
| `archive.org/details/CarnivalofSouls` | `promo` | movie | 24 h | Public domain (archive.org) |
| `archive.org/details/Dragnet1951` | `clip` | auto | 24 h (`pick: random`) | Public domain (archive.org) |

Genre discovery (`sources.discover`) is on: it only accepts Creative Commons or
public-domain results and credits the uploader, so everything it can add is
licensed — but the originality question applies to it exactly as it does below.

## 1. Copyright: clean, with one chore

*Carnival of Souls* (1962) and the 1951–54 *Dragnet* episodes are public domain in
the US — their copyrights were not renewed — so uploading them is not a takedown
risk. That is the strongest position a clip channel can start from, and it is why
this isn't a red flag.

Two caveats that a lawyer would add and code cannot check:

- "Public domain" on archive.org is a claim made per item, sometimes by the
  uploader. Spot-check the item page's rights statement before you build a page
  around it, and keep a note of what you checked.
- A PD *film* can still contain non-PD elements (a licensed music cue, a restored
  scan with its own rights). Low risk here; non-zero.

## 2. Originality: the actual problem

Both platforms' rules are about **added value**, not about pixels or ownership:

- TikTok: content is ineligible for the For You feed "if it includes unoriginal or
  reused material **without anything new**".
- YouTube: **Reused Content** — material from other sources without meaningful
  commentary, transformation or educational value — is not monetisable, and since
  2025 *inauthentic* content is rejected too.

Being public domain does not help here. A promo cut of a 1962 film with a
text-to-speech hook line is, to a reviewer, reused footage with a caption. The
pipeline's contributions — punch-in zoom, colour grade, word-by-word captions, a
rotating hook voiceover, a retention line — change pacing, not authorship. They
are exactly the "cosmetic" transforms the policies are written against.

### What would actually clear the bar

Pick one and make it the channel's thing, because a review looks at the whole
page, not one upload:

1. **Commentary / analysis.** You talk over or cut between the clip explaining
   what is happening and why it matters — film history, "why this scene still
   scares people", the production story. Even a short scripted intro plus an
   on-screen analysis beat per clip changes the character of the upload.
2. **Curated ranking or comparison.** "Five moments that invented the modern
   horror film", with the clip as evidence inside an argument you are making. The
   selection and the argument are the original work.
3. **Transformation with a point of view.** Modern re-cut, re-scored, re-framed
   with your own narrative spine — not "the same scene, slightly zoomed".

None of those are config settings. They are the part where the channel becomes
yours; the pipeline's job is to get clean vertical clips in front of you fast so
you have time to add them.

## 3. Concrete changes to this config

Done:

- **`content_type: "episode"` on Dragnet → `clip`.** Publishing whole episodes was
  the single riskiest setting in the file; clips of the best moment at least put a
  selection in front of the viewer, and the audit no longer flags it.
- **The duplicate *Carnival of Souls* entry is gone.** The `recap` pointed at the
  same film as the `promo`, so the duplicate gate would block one of them almost
  every run; one entry doing one job is cleaner than two competing.

Still yours to do:

- **`edit.watermark` is still `@YourPage`.** It burns into every clip. Set it to
  your real handle before the first publish, or clear it — a placeholder handle is
  a small but stupid thing to have in a review.
- **Keep `caption.credit` as it is** (`via {source}` with
  `source_name: "Public domain (archive.org)"`). A visible provenance line is
  exactly what you want a reviewer to see.
- **`pick: "random"` on Dragnet is good** — it spreads uploads across the back
  catalogue instead of re-cutting the same episode.

## 4. Self-sourcing does not change this

Discovery (`sources.discover`) widens where footage comes from, not what is
allowed: Creative Commons or public domain only, licence read per video, uploader
credited, unreadable licence skipped, and every find is per run. A live check
against the real search returned one CC-BY video and dropped the rest for having
no reusable licence — the guard works, and it is also the reason discovery yields
badly-shot generic content rather than a curated channel. It solves *supply*, not
*originality*.

## 5. What the machine already guarantees

- Nothing publishes without a review path: your ✅ in manual mode, or the quality
  gate plus (by default) a 30-minute veto window in automatic mode.
- Clips are 62 s+ by default, so TikTok's 1-minute Creator Rewards floor is met —
  the remaining blocker for TikTok payout is originality, not length.
- Near-duplicate uploads are caught by perceptual hash, silent/black clips are
  caught by probe, and X-rated words are blocked from titles.
- Rate control: 3 posts/day per account, 8/day overall, 20 minutes apart, 3 per
  run — a person-shaped cadence.

## Verdict

Rights: **good** — public domain sources plus a CC-only discovery gate. Originality:
**not yet** — and it is the only thing standing between this pipeline and
monetisation. Technical output is no longer the constraint (the audit reports no
risks; a real 70 s clip from *Carnival of Souls* passed the gate at 1080×1920); the
missing ingredient is a format that adds something.
