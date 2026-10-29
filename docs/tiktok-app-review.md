# TikTok app review — paste-ready answers for KClips

Everything below matches what the code in this repo actually does, so the answers
survive review rather than describing a product that does not exist.

Live site: <https://clipforge-site-kc-lip.vercel.app/>

## 1. App details fields

| Field | Value |
| --- | --- |
| App name | `KClips` |
| Category | `Video editing` (fallback: `Utilities`) |
| Terms of Service URL | `https://clipforge-site-kc-lip.vercel.app/terms/` |
| Privacy Policy URL | `https://clipforge-site-kc-lip.vercel.app/privacy/` |
| Web/Desktop URL | `https://clipforge-site-kc-lip.vercel.app/` |

**App description** (limit is 120 characters — this is 94):

```
KClips turns long videos into vertical clips and posts them to the TikTok account you connect.
```

Alternatives if that reads too close to something else (87 and 95 chars):

```
Cut long videos into vertical clips and publish them to the TikTok account you connect.
```
```
KClips cuts your long videos into vertical clips and publishes them to your own TikTok account.
```

**App icon:** 1024×1024 PNG, no transparency. Still missing from this repo — it
is the one asset the portal will not accept a placeholder for.

## 2. Products and redirect URI

Add both products, then register the redirect exactly as written:

- **Login Kit**
- **Content Posting API**
- Redirect URI: `http://127.0.0.1:8790/callback`

That port is `CLIPFORGE_OAUTH_PORT` in `clipforge/oauth.py` (default `8790`).
TikTok only accepts a loopback redirect with an explicit port for a desktop app,
which is what this is. If the port is ever changed, the registered URI has to
change with it, character for character.

## 3. Scopes and why each one is needed

| Scope | What KClips does with it | Where |
| --- | --- | --- |
| `user.info.basic` | Shows which TikTok account is connected (display name, avatar) and nothing else | dashboard account card |
| `video.upload` | Uploads the clip file the user selected; used for both publish modes | `clipforge/posters/tiktok.py` |
| `video.publish` | Publishes that upload to the account as a post | `clipforge/posters/tiktok.py` |

No scope is requested that the app does not call. There is no `video.list`, no
`user.info.stats`, no analytics read.

## 4. App review description — paste this whole block

```
KClips is a desktop application that turns a long video the user owns or is
licensed to use into short vertical clips, and publishes those clips to the
user's own social accounts through each platform's official API.

Login Kit is used only to connect a TikTok account. The user presses "Connect"
in the KClips window, TikTok's own authorisation page opens in the system
browser, and the user signs in there. KClips never asks for, sees or stores a
TikTok password. The callback is a loopback address on the user's own machine
(http://127.0.0.1:8790/callback), which then receives the authorisation code.

Scopes used:
- user.info.basic: to display which TikTok account is connected, so the user can
  confirm they are publishing to the right account before a post is sent.
- video.upload: to upload the clip file the user has chosen.
- video.publish: to publish that upload to the user's own TikTok account.

The Content Posting API is the only way KClips publishes. The user selects the
clips and the destination account in the app, reviews the caption, and confirms;
KClips then calls /v2/post/publish/video/init/, uploads the file to the returned
URL, and records the publish_id so the same clip is never posted twice. The
privacy level is not hard-coded: KClips queries
/v2/post/publish/creator_info/query/ and picks only from the options TikTok
returns for that specific account.

Data handling: KClips runs entirely on the user's computer. There is no KClips
account system and no KClips server that receives videos, captions or tokens.
Received tokens are written to a local file readable only by that user account,
and clearing the saved credential in the app's account form deletes that token
from disk. The user can also revoke access from TikTok under Settings and
privacy -> Security and permissions -> Manage app permissions. The privacy policy at
https://clipforge-site-kc-lip.vercel.app/privacy/ states this in full.

Distribution and test access: KClips is a Python desktop app. The source, install
steps and a plain-language walkthrough are public at
https://github.com/KenyanSauce/Clipforge and the product page is
https://clipforge-site-kc-lip.vercel.app/. A demo video showing the full flow
(connect, authorise, publish, clip visible on the profile) is attached to this
submission.

Content: KClips does not scrape TikTok, does not download from arbitrary
websites, does not remove watermarks, and does not post on behalf of anyone but
the account owner. Sources are limited to footage the user owns, footage whose
owner invites clipping, or free-licence stock video.
```

## 5. Demo video — shot list

One continuous take, screen recording plus narration, **60–120 seconds**. Reviewers
are checking that the flow is real and end-to-end, so do not cut between
"authorise" and "posted" if you can avoid it.

1. `python main.py desktop` — the KClips window opens. Say what it does in one line.
2. **Connect TikTok.** TikTok's own page opens in the browser. Sign in and approve.
   Let the consent screen with the three scopes stay on screen for a beat.
3. Back in KClips: the account card now shows the TikTok display name and says
   connected. Point out that no password was typed into KClips.
4. Pick a short source video, let the highlight pass run, show the vertical clip
   preview and the caption.
5. **Publish.** Show the app confirming `publish_id`.
6. Switch to the TikTok profile in the browser and show the clip live on the
   account. This is the shot that proves the posting scope works.
7. Say the privacy line: "everything stays on this computer, no KClips server, no
   password, revocable from TikTok settings."

Do not show real personal data you would not publish: use a test account and a
clip you are happy to have public.

## 6. Before pressing Submit for review

- [ ] URL properties verified (currently the blocker — three red warnings, all on
      the `https://clipforge-site-kc-lip.vercel.app/` prefix, so one successful
      verification clears all three)
- [ ] App icon uploaded
- [ ] Redirect URI `http://127.0.0.1:8790/callback` registered under Login Kit
- [ ] Both products added: Login Kit, Content Posting API
- [ ] Scopes saved: `user.info.basic`, `video.upload`, `video.publish`
- [ ] Terms, privacy and web URLs filled and reachable
- [ ] Demo video uploaded
- [ ] Privacy policy and terms both reflect the fields the app actually requests

## 7. After approval — the part that still bites

Approval and the **Content Posting API audit** are different gates. Until the
content-posting audit passes, TikTok answers `403
unaudited_client_can_only_post_to_private_accounts`, so posts land as private
(self-only). `clipforge/posters/tiktok.py` already turns that exact error into a
readable message instead of an HTTP exception, and `postability()` reports the
privacy levels the account really offers at connect time, so the dashboard warns
before a clip is spent on a doomed post.
