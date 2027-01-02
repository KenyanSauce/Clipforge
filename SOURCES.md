# Where the clips come from

| Source | Status | What to do |
|---|---|---|
| NASA YouTube channel | On, in `config.json` | Generally not copyrighted. Skip anything with third-party music or footage. No NASA logo as branding. Rules: https://www.nasa.gov/nasa-brand-center/images-and-media/ |
| Creative Commons YouTube search (podcast interviews, debates, news) | On (`discover`) | Some uploaders label other people's work as CC. Check who really made it. |
| Pexels / Pixabay stock | Needs a free key | Set `PEXELS_API_KEY` or `PIXABAY_API_KEY`, then set `sources.stock.enabled` to true. |
| Our recaps | Built in | `python main.py recaps` |
| Paid clipping campaigns, e.g. https://contentrewards.com | You join | Add only the footage a campaign authorises, follow its brief, and disclose paid posts. |
| Podcasts that give you written permission | You ask | Add their channel URL in the dashboard under Sources. |

Do not add films, TV episodes or other people's videos without permission.

## Reducing the risk of flags (no method guarantees this, or going viral)
- Add something of your own. Since October 2026 YouTube limits reach for re-uploads without significant changes, and reused content can be refused monetisation even with permission.
- Post 1–3 good videos a day, not bursts.
- Watch each video before approving it.
- Label realistic AI-generated or altered content when YouTube asks.
