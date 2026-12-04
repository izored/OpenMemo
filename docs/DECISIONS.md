# Architecture & Process Decisions

Significant decisions about how OpenMemo is built and how I scope changes.
Newest first. Each entry is an ADR (Architecture Decision Record): the context,
the decision, and its consequences, so a future reader knows *why*, not just
*what*.

---

## ADR-030: Music audio comes from add-ons the user chooses; the SpotiFLAC relay is retired

**Date:** 2026-12-04 · **Status:** Accepted · **Supersedes:** ADR-017 and ADR-019 for where the audio comes from (their metadata front-ends stay) · **Relates to:** ADR-001

**Context.** Every Apple Music and Spotify download went through one shared, hobbyist-run relay ported from SpotiFLAC. In August 2026 it stopped answering: its `qbz-oss`, `tdl-oss` and `amz-oss` hosts are NXDOMAIN, song.link's public API answers `401 PUBLIC_API_ACCESS_DEPRECATED`, and upstream rewrote itself as Flacora with no relay at all. Measured on the live library: 237 of 366 music-link tracks in error, 113 of 117 FLAC memos with no file on disk, last FLAC pulled 2026-08-10. Nothing was coming back.

**Decision.** openMemo ships no audio source. The user adds lossless add-ons in Settings, speaking BitChord's open HTTP add-on protocol (the one OpenTune and its community add-ons use), and an opt-in lossy fallback through yt-dlp covers the rest. The protocol handling, tier negotiation, identity rules and FLAC header check are adapted from OpenTune (GPL-3.0, compatible with openMemo's AGPL-3.0 under section 13 of both) and credited in the source. The relay code is removed: `music_relay.py`, its verification routes and `/session-grant`, the Qobuz and song.link chain in `spotiflac.py` and `apple_music.py`, and its Settings card.

- **Same recording or nothing.** Title, artists and a length within three seconds must agree, and an instrumental, karaoke or remix only wins when it was asked for. A stream must be native FLAC whose header agrees before anything downloads, and the finished file must decode to the song's length.
- **A FLAC on disk is only replaced by a better FLAC.** Enforced in `fetch_track`, not the UI.
- **Add-on URLs are secrets.** They can carry a token, so they stay in the settings file and only name and host cross the API.

**Consequences.** No single third party can take music import down again, and no default sends anything anywhere: with no source set up, the music-link routes 404. The cost is that a user has to find a source. Spotify and Apple Music stay metadata front-ends, so ingestion, playlists and the localize pipeline are unchanged.

---

## ADR-029: When a page is walled, read the payload it still ships

**Date:** 2026-09-10 · **Status:** Accepted · **Relates to:** ADR "scope is the memo type, not the one provider", ADR-001

### Context

A Facebook photo album was saved as a video for the fifth time. The memo
(`facebook.com/share/1VAZoyFq8Z/`, four photos, no video anywhere on the post)
was typed `video`, held no gallery, and its download failed with
`Cannot parse data` because there was nothing to download.

Each previous fix was correct and none of them could have caught this, because
three separate things were wrong at once and any one of them alone produces the
same wrong memo:

1. **The share wrapper had a spelling we did not know.** `core/permalinks`
   matched `/share/p|v|r|g/<code>` and Facebook also hands out a bare
   `/share/<code>`. `post_scope` answered None, so `resolve_permalink` returned
   at its own guard without following the 302 to
   `/groups/OctaneRender/posts/3525920920918294`, and no scope was ever passed
   to the render. `_landed_rescope`, the designed second line, needs a scope to
   retry from and so never ran either.

2. **The scope cannot work on this page at all.** Measured live: a logged-out
   browser on that permalink gets a login wall. 13 anchors, 511 characters of
   body text, zero anchors containing `/posts/`, and no change over a
   12-second poll. There is no post subtree to narrow to. Every network
   openMemo reads this way assumes the post renders; Facebook group posts do
   not.

3. **`og:type` is a lie.** Served to a link-preview crawler with no wall in
   front of it, that album reports `og:type: video.other`. `og:image` is one
   image by specification and can never say "album". The two metadata fields
   that claim to answer the question are useless here.

With no evidence at all, `classify_media` falls back to `video` because
`facebook.com` is a video host. That fallback is right and stays: a private or
region-locked video arrives with no evidence either, and guessing anything else
loses a real one. The problem was never the fallback. It was that nothing ever
reached it with any evidence.

### Decision

**Follow anything wrapper-shaped, and decide what it is by looking at where it
lands.** `is_share_wrapper` no longer depends on `_SHAPES` being complete. Any
`/share/...` path, and any short opaque path on `fb.watch` / `fb.me` /
`l.facebook.com`, is worth one HEAD request; whether the destination is a post
is then answered by the destination itself. `_SHAPES` has now been incomplete
twice, so the redirect gate stops depending on it. A spelling we have never
seen costs one HEAD and then works.

**When the DOM scope fails, read the post's photo set out of the page's own
payload** (`core/facebook.album_photos`). The walled page still ships the post
JSON, and it names the photos as `/photo/?fbid=<photo>&set=pcb.<post>`. The
`pcb.<post>` anchoring is what makes this safe and is the same guarantee the DOM
scope existed to provide: a neighbouring post's photos carry a different set id
and are ignored. Each photo id resolves to a full-size JPEG through the crawler
media endpoint with the link-preview UA and no session.

This runs only when the scope found nothing, so a page that scopes normally is
untouched, and it is a no-op everywhere but Facebook.

### Consequences

- The album that prompted this now resolves to `type: image` with a four-slide
  gallery, verified by running `extract_video` against the live URL inside the
  production container.
- A real Facebook video still resolves to `video` with no gallery, verified the
  same way on `facebook.com/share/r/1D7PWBAeUB/`.
- openMemo now depends on the shape of Facebook's payload links. That is a
  reversal of the "no per-host code" preference, taken deliberately: the
  host-blind mechanism cannot see a page that is not rendered, and the
  alternative is continuing to guess. It lives in one module next to
  `core/instagram` and `core/threads`, which are per-host for the same reason.
- `resolve_tier` still records `scope:page` for these, which is honest: the
  narrowing did fail, and the album was recovered by other means.
- Every fix here is exercised in `backend/tests/test_facebook_album_wall.py`,
  which runs the code rather than grepping it, and was watched failing against
  the pre-fix behaviour.

---

## ADR-028: A download is decided by host, not by predicted size

**Date:** 2026-09-10 · **Status:** Accepted · **Relates to:** ADR-001 (one rule across a memo type, no per-host branches), ADR-025 (local-first)

### Context

A memo saved from `facebook.com/share/r/1D7PWBAeUB/` held a thumbnail and
nothing to play. The video was reachable the whole time: yt-dlp inside
openMemo's own container reads that exact link and offers eight formats up to
1920p. openMemo never asked, because `facebook.com` sat on `_EMBED_VIDEO_HOSTS`,
a list of hosts trusted to play their own videos, whose members are deliberately
left where they are. Fetching the player openMemo would have used returns a page
with no video element and a login prompt, so the trust was misplaced and the
list had no way to find that out.

That is the shape of the objection to a host list, and it is a fair one. A host
list is a promise about the future that the list cannot keep. The same host
serves a 24 second reel and a two hour stream, and only one of those belongs on
a disk.

So the obvious replacement was tried: ask yt-dlp what the best rendition weighs,
keep it under a ceiling, save a link over it. It measured correctly on three
live links. It was reverted the same day.

### Decision

**Downloads are decided by host. A size rule is not adopted.**

Facebook comes off the trusted-player list and its videos download like any host
without a dependable player. Every other host keeps its old answer.

Quality is separate, and unbounded by default: an archive copy is kept at the
host's best. A ceiling is available in Settings and is switched off, because a
ceiling that has to be discovered and removed is a ceiling nobody chose.

### Why the size rule lost

Recorded in full, with the reproductions, in
`docs/parked-2026-09-09-download-policy.md`. In short:

1. **The probe endpoint was an SSRF primitive.** The host gate was a substring
   test and the URL validator has no private-address check, so
   `http://youtube.com@127.0.0.1:11434/api/tags` passed, typed as a video, and
   was handed to yt-dlp. Unauthenticated, no memo created, fast negative path.
2. **It could not see most of a real library.** A prediction is only attached in
   the generic yt-dlp branch. Instagram and Threads return earlier through their
   own resolvers. Of 361 live video memos with a file on disk, 36 were on hosts
   where a prediction was possible at all, so "size decides now, not host" was
   false for 90 percent of saves.
3. **It priced a different file than the one that downloads.** The predictor took
   the tallest format, the selector prefers mp4 first, and ties were broken by
   list order. One constructed case predicted 715 MB and refused a 79 MB
   download; another predicted 71 MB for a 286 MB one.
4. **A live stream has no duration** and fell back to the host list anyway, which
   on an unknown host means downloading until the 1800 second timeout.

The lesson worth keeping is narrower than "size beats host". It is that a
prediction has to name the exact artefact the download will fetch, or it is not
a prediction of anything. Until it does, a host list is a worse rule that is
honest about being one.

### Consequences

- A long Facebook video now downloads in full. Clips are small (five in one
  library, median 3.6 MB), so the exposure is a rare long video rather than a
  routine one. This is the accepted cost of the smallest fix.
- The doorway inconsistency stays: saves arriving through the Telegram relay set
  `force_localize` and download regardless, while a paste obeys the list. That
  is why one library held 324 of 324 Instagram videos and a Facebook link with
  nothing. Not addressed here.
- `backend/tests/test_facebook_video_downloads.py` asserts both halves, that
  Facebook moved and that nothing else did, so a future edit to the list is a
  decision rather than an accident.
- Any future probe endpoint that reaches out on a user-supplied URL uses
  `validate_proxy_url`, parses the host rather than substring-matching it, and is
  bounded by a semaphore. `asyncio.to_thread` shares its executor with downloads
  and transcription.

---

## ADR-027: A permalink page is scoped to its post before anything reads it

**Date:** 2026-09-01 · **Status:** Accepted · **Relates to:** ADR-001 (changes are systematic across a memo type), ADR-002 (self-hosted headless Chromium)

### Context

Saving `threads.com/@medallomami_/post/Dcq6Ff4DHeR`, a post of six photographs,
produced a `video` memo playing a 1.4 MB mp4 that belonged to a different
author, with Meta's cookie-consent screen as its body text. Three distinct
failures, and it is worth naming all three because they had one cause.

1. **Typed from the domain.** `threads.com` is in `_VIDEO_DOMAINS`, so
   `detect_url_type` said "video". yt-dlp has no Threads extractor, so the
   fallback in `extract_video` stamped `type = "video"` unconditionally. Nothing
   in that path ever asked whether the post held a video. This one held none:
   the live page has zero `<video>` elements.
2. **The clip came from the post next door.** A permalink page is one post
   sitting on top of a feed of other posts. `sniff_media` scrolled every
   `<video>` on the page into view and played it, then took the largest media
   response. The mp4 belonged to a post in the "Related threads" list.
3. **The body was a cookie gate.** A cold browser profile is served Meta's
   consent screen instead of the post. It parses cleanly, into a memo whose
   content is the cookie policy and a list of "Learn more" links.

Every reader in the codebase that answers "what is on this page" — largest
image, stage image, play-every-video, extract-the-text — was operating on the
whole document. On a permalink page that is the wrong document.

### Decision

**Before anything reads a permalink page, narrow it to the post.**

Three pieces, none of them host-specific:

- **`core/permalinks`** turns a URL into `{prefix, kind}`. `prefix` is the path
  through the post id, with the slug and query dropped, because Reddit spells
  one post as both `/r/x/comments/abc` and `/r/x/comments/abc/a_title/` and the
  match has to be a prefix test. `kind` is the token before the id (`post`,
  `p`, `status`, `comments`, `video`), which is what makes "another post's
  link" detectable without knowing the site.
- **`headless.render_page(scope_permalink=…)`** walks out from the post's own
  permalink anchor and stops at the first ancestor that links to a *different*
  permalink of the same kind, then tags what is left `data-om-scope`. Every
  reader queries that tag when it exists. A post links to itself from several
  places, so every self-link is expanded and the richest result kept.
- **`core/social`** types the post from what the scope holds: a player inside
  the post is a video, stills are an image with a gallery, a scope carrying text
  and no media is a text post.

Two rules that fall out of this and are load-bearing:

- **A carousel is enumerated, not paged.** Threads lays its slides out in a
  horizontal strip with no Next control, so the click-driven walk that works on
  Instagram reads one slide and stops. Enumerating the scope reads all six.
- **Slides come from the widest `srcset` entry, not `currentSrc`.** A carousel
  renders at thumbnail size, so `currentSrc` is the 320 px rendition of a
  3072 px photograph. Keeping a copy forever and keeping a preview forever are
  not the same feature.

Separately, and applying to every host rather than only these: a cookie-consent
gate is **declined** before the page is read, and detected rather than parsed if
it survives the click. The label list is decline-only by construction, so the
mechanism cannot accept a banner on the user's behalf.

### Consequences

- Adding a network is one regex in `_SHAPES`. Threads, Reddit, X, Instagram,
  TikTok, Bluesky and Facebook are covered by one list, per ADR-001: the scope
  is the memo type, not the provider that prompted the work.
- **Failure direction is the old behaviour.** A URL that is not a permalink is
  not scoped. A scope that comes back empty is not trusted, so a page the walk
  could not read keeps the unscoped pick, and `classify_media` still answers
  `video` when it has learned nothing. A private or region-locked video is never
  downgraded to a bookmark because the render failed.
- A resolver's verdict now outranks the domain in `derive_memo_type`, so the
  background sorter cannot drag a Reddit text post back to `video`.
- The scope walk is DOM-shape dependent and will drift when a network
  restructures its markup. It fails to `scoped = False`, which is visible in the
  memo (a post typed from the domain again) rather than silent.
- Existing memos are not rewritten. Re-pull repairs one.

---

## ADR-026: The vector store is embedded only. There is no ChromaDB server.

**Date:** 2026-08-19 · **Status:** Accepted · **Relates to:** ADR-014 (a live-only vector index)

### Context

`docker-compose.yml` carried a `chromadb` service from the initial commit until
3.13. The backend never used it. `backend/db/chroma_client.py` has opened a
`chromadb.PersistentClient` against `CHROMA_PERSIST_DIR` since the first commit
and has never been edited; there is no `HttpClient` anywhere in the repo, no
`CHROMA_HOST`, no reference to the service name as a hostname, and no
`proxy_pass` to it in nginx.

Two independent reviews on 2026-08-19 went further and found the container was
not merely unused but inert, and that the documentation describing it was wrong
in a way that had already cost debugging time:

- The compose file mounted `./data/chroma` to `/chroma/chroma`, the Chroma 0.x
  default persist path. The image had moved to `/data` in the 1.x line. The
  running server reported `persist_path: "/data"` and `Saving data to: /data`,
  so **the mount never took effect**. The container's own database was 188KB
  with **zero collections**, while the real store on the host was 27MB with
  1069 embeddings and exactly one writer, the backend.
- The two-writer corruption that `docs/INSTALL.md` warned about therefore never
  happened. Verified rather than assumed: `pragma integrity_check` returned
  `ok`, the migration table ended at the 0.5.x set matching the pinned
  `chromadb==0.5.5`, and `journal_mode` was `delete` rather than WAL, so the
  bind-mount WAL hazard did not apply to that file at all.
- `docs/INSTALL.md` claimed the container existed "for external inspection" of
  the vector store. It was never looking at the vector store.
- Section 5 of `Specs/worktree-dev-setup-issues.md` recorded an unresolved 404
  on `http://localhost:8001/api/memos`, whose `chroma-trace-id` response header
  was read as confirming the responder was the FastAPI app. It confirmed the
  opposite. Port 8001 was this service.

What the service did carry was a real future hazard: a read-write mount of the
live 0.5.5 store into an unpinned `:latest` image. If a later image default
moved back to `/chroma/chroma`, a Chroma 1.x server would open the store and
migrate it forward irreversibly, after which the pinned embedded client could no
longer read it. Every `docker compose pull` re-rolled that die.

### Decision

**Remove the service. The vector store is embedded, on disk, single-writer.**

Nothing replaces it. Inspecting the store means pointing a `PersistentClient` at
`data/chroma` from a script, or copying the file and querying the copy. Never
open the live store read-write from a second process.

### Consequences

- Port 8001 is free. A worktree backend bound there will no longer be shadowed.
- One fewer image, one fewer unauthenticated published port.
- The `:latest` migration hazard is retired permanently.
- Applying it requires `docker compose up -d --remove-orphans`. Plain
  `docker compose up -d` prints an orphan warning and leaves the container
  running, and `restart: unless-stopped` survives reboots.
- `data/chroma` is untouched by the removal, and is in no backup scope. That is
  acceptable because it is derived: `POST /api/maintenance/reindex` rebuilds it
  by re-embedding every live memo. It costs time, not data.

### Recovery: the exact block that was removed

Restoring it is `git revert` of the commit that removed it, or pasting this back
into `docker-compose.yml` under `services:` and running `docker compose up -d`.
Kept here verbatim so a future reader never has to dig through history.

```yaml
  chromadb:
    image: chromadb/chroma:latest
    ports:
      # Loopback only: this is the vector store, unauthenticated, holding an
      # embedding of everything in the library.
      - "127.0.0.1:8001:8000"
    volumes:
      - ./data/chroma:/chroma/chroma
    environment:
      - ANONYMIZED_TELEMETRY=FALSE
    restart: unless-stopped
```

Restoring it restores the mount bug and the migration hazard with it. If the
real goal is inspecting the store, do that from a copy instead.

---

## ADR-020: Phone capture goes through a Telegram relay inbox, never a direct connection to the backend

**Date:** 2026-07-24 · **Status:** Accepted — building · **Builds on:** ADR-012 (user-supplied cookie jar for restricted downloads), ADR-002 (self-hosted headless Chromium), ADR-008 (never block the event loop), ADR-001 (define shared things once)

### Context

The recurring real-world moment: an Instagram photo post worth keeping, seen on the
iPhone, several times a day. Wanted: tap Share, file it into an openMemo collection with
the photo stored locally, the caption captured, and the AI tag pass run — without leaving
Instagram and without parking the post in some other Instagram account's saved pile.

Three hard constraints shape the solution:

1. **openMemo has no authentication.** Every API route is open to whoever reaches the
   port. Any design that exposes the backend to the phone directly — port forward,
   public tunnel — exposes the entire library. A VPN mesh (Tailscale) fixes reachability
   securely, but demands the VPN be connected *and* the PC be awake at the moment of
   capture; a failed save silently loses the post. Capture happens on café 5G at 3pm;
   the PC is often asleep.

   > **Later (ADR-024, Mesh).** This constraint held and shaped that feature too.
   > Mesh never exposes the app: it runs a separate listener on its own port that
   > serves one sync channel and nothing else, so the unauthenticated API stays
   > unreachable. Reaching another network is an overlay's job, never a port
   > forward. The reasoning here is why.
2. **iOS offers no Web Share Target.** A PWA cannot appear in the Instagram share sheet
   on iOS (Android-only API). The native-feeling options are an iOS Shortcut or sharing
   to an app that already exists in the sheet.
3. **Instagram resists server-side extraction.** yt-dlp handles reels but is a video
   tool — photo-only `/p/` posts routinely fail. Anonymous page fetches hit a login
   wall. Any reliable photo pull needs session cookies (the ADR-012 jar pattern) and a
   photo-capable extractor.

### Decision

**Capture is a store-and-forward relay: the phone drops the post URL into a Telegram bot
chat, and the backend long-polls Telegram *outbound* to collect it. The phone never
connects to openMemo at all.**

- **Share flow.** Instagram → Share → Telegram → bot chat. Two taps, native share sheet,
  no Shortcut, no VPN. The bot chat is also the feedback surface: the backend replies
  "Saved ✓" with an inline keyboard of collections, so filing is one optional tap
  *after* the save instead of a blocking menu *before* it.
- **Store-and-forward beats direct HTTP.** Telegram is the always-on queue: PC asleep →
  the message simply waits; the poller drains the backlog on wake using `getUpdates`
  offset acknowledgement. No inbound port, no webhook, no public URL, nothing new
  exposed. This one property dissolves the whole "lost save" failure class instead of
  patching it with retry logic on the phone.
- **The poller is a lifespan background task** (`backend/services/telegram_relay.py`),
  fire-and-forget with done-callback logging like every other background job (ADR-008 —
  long-poll timeout runs on the event loop's clock, never blocks it). It processes
  messages only from the single configured Telegram user ID; everything else is ignored
  and logged. The bot token and allowed ID live in the app-settings JSON with
  presence-only exposure over the API — the exact pattern of the ADR-012 cookie jar.
- **Ingest is the existing pipeline, called directly.** The relay extracts the first URL
  from the message and invokes the same code path as `POST /api/ingest/url` — no
  HTTP-self-call, no parallel ingest world (ADR-001). Saves land in an auto-created
  "Bot Inbox" collection; a `source_url` match short-circuits to "Already saved ✓"
  instead of minting a twin memo.
- **Instagram photo posts resolve down a three-tier ladder, best first.** (The "zero
  extraction changes" v1 died on contact: the existing pipeline filed a photo post as
  a "video" memo wearing Instagram's embed — no local image, and "Make it local" is a
  video downloader that can never fetch one.) A `/p/` URL that yt-dlp declines ("No
  video formats found") is treated as a photo and resolved by: **(1) gallery-dl + the
  ADR-012 cookie jar** — Instagram's full display file, uncropped; **(2) the ADR-002
  headless renderer's largest-visible-image grab** — ~1080 px, uncropped, no cookies
  (Docker only; patchright isn't in the dev venv); **(3) the crawler-UA og:image** —
  a 640 px square **crop** Instagram's CDN bakes into the signed URL (`stp=c…`;
  stripping it returns 403 — verified). The winning tier is logged per save. Two
  guards keep videos out: a `/reel/`–`/tv/` path check (Instagram's crawler pages
  do NOT reliably carry `og:video` — a live reel came back og:image-only) and the
  `og:video` tag for ambiguous `/p/` video posts. Resolution ceiling is Instagram's,
  not ours: uploads are re-encoded server-side (~1080–1440 px max anywhere); the true
  original never leaves Instagram.
- **Every relay save can force the local pull** (`telegram_force_localize`, default
  on, a Settings toggle — not hardcoded): video/audio downloads on save regardless of
  the embed-host rule and the `auto_download_*` prefs, because an on-the-go capture
  should survive takedown with no manual "Make it local" visit. Off = bot saves follow
  the same rules as a WebUI paste.
- **The receipt reaches every collection.** The "Saved ✓" reply pages through ALL
  standard collections (‹ 1/N ›, 8 per page — Telegram caps callback payloads, so
  8-char id prefixes resolve back via LIKE), and replying to any receipt with a
  collection name moves the memo by match (exact → prefix → substring). Receipt→memo
  routing is an in-memory map; a restart only degrades text-replies on old receipts —
  buttons keep working, their ids live in the callback data.

### Consequences

- The save path works from anywhere with internet, with the PC in any power state, and
  adds zero attack surface: the backend only ever dials out to `api.telegram.org`.
- The post URL transits Telegram's servers. Acceptable: it is a public Instagram URL,
  not library content; the memo itself never leaves the machine.
- Telegram becomes a soft dependency for *capture only* — if the poller dies or Telegram
  is unreachable, the app itself is untouched (liveness stays dependency-free, ADR-008)
  and messages queue server-side until polling resumes.
- Cookie rot is the maintenance tax: Instagram sessions expire every few weeks, and the
  chain's photo links degrade until the jar is refreshed via the ADR-012 walkthrough.
  The bot reply makes the expiry loud at the moment of capture.
- The relay pattern is platform-neutral by construction: any URL shared to the bot —
  TikTok, an article, a YouTube video — rides the same pipeline the WebUI uses, so
  "Instagram capture" is really "phone capture" with Instagram as the motivating case.

---

## ADR-019: Apple Music is a second SpotiFLAC front-end; Qobuz stays the only audio source

**Date:** 2026-06-13 · **Status:** Shipped, audio source superseded by ADR-030 (relay retired 2026-12) · **Builds on:** ADR-017 (Spotify links resolve to lossless FLAC through a no-account chain), ADR-001 (define shared things once)

### Context

ADR-017 framed Spotify as a *metadata front-end*, not an audio source: the lossless FLAC comes from Qobuz, reached by an ISRC, and **everything from the ISRC step on is already platform-neutral** (`_resolve_isrc` feeds *any* URL to song.link; the param is named `spotify_url` but the logic never looks at the host). That framing left an obvious opening — a second front-end is just a URL parser plus a metadata reader; the entire back half is reused.

Apple Music is the natural next one. People paste Apple links as often as Spotify, it is not a yt-dlp source either, and a probe proved the page is readable without any account: `music.apple.com` serializes the full tracklist server-side in a `<script id="serialized-server-data">` block, and an Apple track URL resolves through song.link → Deezer to an ISRC exactly like a Spotify one.

The temptation, again, is a parallel Apple-specific download world. ADR-017 already refused that for Spotify.

### Decision

**Add `backend/core/apple_music.py` as a thin front-end and import SpotiFLAC's neutral back half verbatim — no audio code is rewritten, no second pipeline is created.**

- `apple_music.py` owns only what is genuinely new: `parse_apple_url` (store-optional, `?i=`-aware so a track-on-album URL classifies as a track), an `{w}/{h}/{f}` artwork substituter, and two readers over `serialized-server-data` (`apple_track_meta`, `apple_collection_meta`). It imports `_resolve_isrc`, `_qobuz_track_match`, `_community_flac_url`, `_tag_flac` (and `_BROWSER_UA`) from `spotiflac.py`. **Qobuz stays the sole audio source.**
- **One dispatch point, reused.** `is_apple_track_url` is checked beside `is_spotify_track_url` inside the shared `localize_memo_task`; an Apple track routes to `download_apple_track`, writing the same `pending → processing → done | error` status. The per-track chip, **Download all**, and playlist auto-download all handle Apple with zero extra wiring — the ADR-015/017 seam, paid for once.
- `POST /api/ingest/apple` (+ `/probe`) is a verbatim sibling of the Spotify pair and **reuses the same `SpotifyProbe`/`SpotifyIngest` request bodies** (identical contract). A track becomes one music memo; an album/playlist becomes a playlist collection + one memo per track, each `source_url` set to its canonical Apple URL (which carries `?i=`) so the dispatch above just works. `source_domain = music.apple.com`.
- **Frontend generalises, doesn't fork.** `appleKind` mirrors `parse_apple_url`; a `losslessLink(url)` helper returns `{ provider, kind }` for either platform, and `MusicAddModal` is rewritten around a single `provider` notion (badge, preview copy, probe call, ingest call all provider-aware) instead of hard-coding Spotify.

### Consequences

- A track that exists on Qobuz resolves identically whether it arrived from Spotify or Apple — same ISRC anchor, same FLAC. A track not on Qobuz fails the same way it does for Spotify (`error`, retryable); the chain falls back to a "title artist" Qobuz text search when the ISRC is missing, so most mainstream tracks still land.
- **No serialize cap at playlist sizes that matter.** Spotify's embed truncates long playlists near ~50; Apple's server HTML serialized **67/67** tracks on a 67-track test playlist (footer agreed: "67 songs"). v1 accepts whatever the no-auth page serializes — same spirit as ADR-017's cap, but a much higher ceiling. Pulling an arbitrarily long list would need Apple's authenticated amp-api (a MusicKit developer JWT) — deliberately out of scope for the no-account path.
- Apple's track items differ from Spotify's embed in two ways the reader handles: a flat `artistName` is preferred over joining `subtitleLinks`, and on an *album* page the per-track items carry no album name or art (the album shares one header artwork), so a single-track save backfills album + cover from the header section.
- Availability is still third-party and still non-load-bearing: if Qobuz/community endpoints disappear, both Spotify and Apple ingest fail per track and nothing else in the app is touched. (Verified during build: the final FLAC fetch returned `503` from the shared community endpoint — and the existing Spotify path returned the same `503` at the same moment, confirming the Apple front-end reaches the chain identically.)

---

## ADR-018: The Music hub is a rails-first surface, and sideways rails own their wheel axis

**Date:** 2026-06-12 · **Status:** Shipped · **Builds on:** ADR-015 (playlists are collections, music lives on its own page), ADR-016 (one shared PageHeader), ADR-001 (define shared things once)

### Context

The Music hub shipped as two flat zones: one playlists row, then the library grid. With albums classified (ADR-017 update) and liked tracks live, the flat row stopped pulling its weight — albums and playlists shared one rail, the newest saves had no stage, and liked songs had no entry point on the page at all. The reference picture is the music app everyone already knows: a tall featured row up top, themed rails below, everything scrolling sideways.

The redesign surfaced a second, sneakier problem: sideways rails inside the Lenis smooth-scroll pane. The rails carried `data-lenis-prevent` (the attribute every vertical scroll pocket uses), and `lenis.css` puts `overscroll-behavior: contain` on every prevented zone. A rail has no vertical axis to give, and `contain` cuts the scroll chain — so a vertical wheel over a rail scrolled *nothing*. The page froze wherever a rail sat under the cursor. Dropping the attribute flips the failure: Lenis preventDefaults every wheel event it sees, so horizontal deltas (trackpad swipe, shift+wheel) die before the rail can use them.

### Decision

**The hub stacks four zones — hero rail, Albums rail, Playlists rail, library grid — and every rail handles the wheel itself: vertical deltas belong to the page, horizontal deltas belong to the rail.**

- **Hero rail.** Big full-bleed cards (280px, 4:5): a synthetic **Favourite Songs** card first (brand-gradient + heart; tap plays every liked track, hover button shuffles), then the newest few saves of any kind. Art fills the card, a gradient veil carries the kind eyebrow, name, and track count bottom-left; play reveals on hover. Albums reuse their single cover, playlists their 4-up collage (`PlaylistCover` stretched full-bleed).
- **Favourite Songs is client-side.** The list API has no `liked` filter; the card fetches the library (the same 200-track cap every queue uses) and keeps the liked ones. A dedicated filter can come later without touching the card.
- **Albums and Playlists split into their own rails** of the existing `PlaylistCard` (drop targets, progress bars and all). The Albums rail hides when no albums exist; the Playlists rail keeps the inline create flow and empty state. Hero items reappear in their kind's rail — deliberate duplication, same as the reference apps.
- **Rails drop `data-lenis-prevent`.** A vertical wheel over a rail goes to Lenis and page-scrolls smoothly, exactly like everywhere else on the page.
- **A native non-passive wheel listener claims the horizontal axis.** Bound once per rail element (WeakSet-guarded ref callback): when `|deltaX| > |deltaY|` it preventDefaults, stops propagation before Lenis's wrapper listener, and applies `scrollLeft += deltaX`. React's synthetic `onWheel` cannot do this — React 17+ attaches wheel passively at the root, so `preventDefault` is a no-op there.
- **`overscroll-behavior-x: contain`** on the rails, so a flick past the rail's edge never turns into the browser's back/forward gesture.

### Consequences

- Wheel behavior is uniform: vertical input always scrolls the page smoothly, no dead zones. Sideways input (trackpad swipe, shift+wheel — Chrome reports shift+wheel as `deltaX`) slides the rail under the cursor.
- The playlist detail view is untouched; this is hub information architecture only.
- The hero features the newest four saves regardless of kind. No pinning or curation — recency is the rule until someone needs more.
- The liked card renders even with zero liked tracks (tapping it just queues nothing). Accepted: it doubles as the feature's discovery point.
- Other horizontal rails that land inside a Lenis pane must copy this pattern (bind the listener, skip the prevent attribute) — `data-lenis-prevent` remains correct only for vertical scroll pockets like the sidebar and the up-next popover.

---

## ADR-017: Spotify links resolve to lossless FLAC through a no-account provider chain, and the Music page owns its own add surface

**Date:** 2026-06-12 · **Status:** Shipped, audio source superseded by ADR-030 (relay retired 2026-12) · **Builds on:** ADR-015 (playlists are collections, tracks are audio memos), ADR-005 (music is a first-class media experience), ADR-004 (one shared engine pulls remote media), ADR-001 (define shared things once)

### Context

Music V2 (ADR-015) ingests YouTube / YouTube Music / SoundCloud / Bandcamp through yt-dlp, which means lossy audio and, for Spotify, nothing at all: Spotify is not a yt-dlp source and exposes no download. People paste Spotify links anyway, and they want their music in lossless quality. [SpotiFLAC](https://github.com/spotbye/SpotiFLAC) (a Go/Wails desktop app, MIT) already does exactly this without any account — it reverse-engineers the Spotify web player for metadata and pulls the audio from lossless community providers.

The temptation is to bolt a second, Spotify-specific download world onto the side: its own job runner, its own status, its own player wiring. ADR-015 already paid down that exact debt for playlists.

### Decision

**Port only the happy path into one Python service, and funnel Spotify through the pipeline that already exists.**

- `backend/core/spotiflac.py` re-implements the auth-free chain: the public `open.spotify.com/embed` page (`__NEXT_DATA__`) gives title / artist / cover and album/playlist track lists with **no token and no TOTP**; song.link (Odesli) + Deezer resolve an ISRC; the signed Qobuz public API (embedded default app credentials, MD5 request signature) turns the ISRC into a Qobuz track id; the SpotiFLAC community endpoint (`/api/dl`) returns a **direct** FLAC stream URL, which we stream to `FILES_DIR`.
- **Qobuz only, on purpose.** Its community provider hands back an undecrypted FLAC. Tidal and Amazon return encrypted DASH / MP4 (CENC) that would need an MP4 decryptor plus ffmpeg — out of scope for a first cut. The resolver is provider-shaped so they can slot in later; the `music_provider` setting exists already so adding them needs no migration.
- **One dispatch point.** A Spotify track source is detected inside the shared `localize_memo_task`; it routes to the FLAC resolver instead of yt-dlp and writes the same `pending → processing → done | error` status. So the per-track download chip, a playlist's "Download all", and playlist auto-download **all** handle Spotify with zero extra wiring — exactly the ADR-015 win, reused.
- `POST /api/ingest/spotify` (+ a `/probe` for the preview) mirrors the playlist ingest: a track becomes one music memo; an album or playlist becomes a playlist-kind collection plus one music memo per track, each track's `source_url` set to its canonical `open.spotify.com/track/<id>` so the dispatch above just works. Same dedupe + reuse rules as ADR-015.
- The Music page gets its **own** bottom-right add panel (`MusicAddModal`), same slide-in gesture and glass as the New-Memo panel, with three tabs (link / upload / new playlist) and a settings drawer for lossless quality + auto-download. On `/music` the FAB opens this instead of the generic panel. The New-Memo panel keeps working for everything else.

### Consequences

- Every existing download affordance gained lossless Spotify for free, because they all pass through the one `localize_memo_task` seam.
- The community endpoint is shared and rate-limited (HTTP 429); SpotiFLAC's retry-with-`Retry-After` backoff is ported, so a single resolve can take a few seconds under load. Sequential playlist downloads keep that polite.
- The embed track list caps at roughly 50 entries for very large playlists — accepted as the cost of the no-account path, same spirit as ADR-015's 100-entry yt-dlp cap.
- The provider endpoints and api key are AES-GCM-obfuscated in the upstream binary; the decrypted values are inlined as documented constants (they sit in a public binary, and they rarely rotate). No `cryptography` runtime dependency was added — the service is `httpx` + stdlib only. A rotation is a one-line edit, with the derivation noted in the source.
- Availability is third-party: if the community endpoints disappear, Spotify ingest fails per track (status `error`, retryable) and nothing else in the app is affected. Lossless Spotify is a bonus capability, never load-bearing.

### Update (2026-06-12, same day)

Three refinements shipped after the first albums went through the chain:

- **Rate-limit second pass.** Even sequential downloads tripped the community endpoint's 429 window on a 10-track album (3 of 10 stuck in `error`). `download_playlist_task` now re-runs every still-errored track once after a 90s cooldown — empirically enough for the window to pass. The retry is cause-agnostic (any `error` gets one more shot), so transient yt-dlp failures benefit too. Single-track ingests keep one attempt; the per-memo retry chip covers them.
- **Albums are not playlists.** `collections.music_kind` (`'album' | 'playlist'`, NULL = playlist) records what the source was: Spotify `/album/` and YouTube `OLAK5uy_` list ids classify as albums, backfilled from `source_url` at startup. Albums render a single cover (one release, one artwork — the 4-up collage is for mixed-art playlists) and an "Album" label on cards, the hero, and the add-panel preview.
- **The FLAC keeps its identity.** The community CDN serves files with zero tags and no art (verified with mutagen). Each download now gets Vorbis tags — title, artist, album — plus embedded cover art. The album name comes from the Qobuz search match, the only place in the chain that has it (the Spotify embed has no album field). It also lands on the memo (`memos.audio_album`, backfilled from album-kind collections) and surfaces in the big player ("album — artist" marquee under the title) and the OS media overlay.

### Update (2026-06-13): quality is automatic — hi-res with a client-side CD fallback

The original note assumed the community relay would "fall back to 16 server-side" when a release has no hi-res master. **It does not** — a 24-bit request for a CD-only track returns **HTTP 400**. Surfaced live: the 2014 *Captain America* soundtrack (no hi-res master) landed in `error` ("Qobuz community API returned 400") with `music_quality = 24` and never downloaded.

- **The resolver downgrades, not the user.** `_community_flac_url` now always asks for 24-bit and, on the first non-200/non-429 response, drops to 16-bit **once** and retries before failing. So every track resolves to the best quality it actually has, with no error.
- **The quality choice is removed from the UI.** The CD/Hi-Res toggle is gone from `MusicAddModal`; `music_quality` defaults to 24 and is no longer surfaced. Quality is picked per track in the background. This intentionally collapses a setting — per the "explicit defaults, fewer knobs" spirit — because the right answer ("best available") needs no input.
- **Shared by both front-ends.** Because the fix is in the neutral `_community_flac_url`, Spotify and Apple Music (ADR-019) both get it for free.

---

## ADR-016: Every page renders one shared PageHeader, never its own header markup

**Date:** 2026-06-12 · **Status:** Shipped · **Builds on:** ADR-001 (define shared things once), ADR-011 (Settings layout)

### Context

Five pages, four header implementations. The Dashboard and Music page rendered the canonical `om-header` (sticky, backdrop blur, eyebrow / title / sub). Collections hand-rolled an `om-colls-headrow` with its own margins. Settings used `om-settings-head` with a smaller title size. Hidden copied the `om-header` markup by hand. On top of that, the page wrappers (`om-colls`, `om-settings`, `om-page`) each added their own top padding, stacking on whatever the header brought.

The visible symptom: line up any two pages and the titles sit on different baselines. Every header tweak had to be repeated per page and was forgotten on at least one. This is the same failure mode ADR-001 bans for providers, applied to layout: a shared thing defined in N places drifts N ways.

### Decision

**One `PageHeader` component owns the header. Pages pass content, never markup.**

- `frontend/src/components/PageHeader.tsx` renders the full skeleton: the sticky blurred `om-header`, an optional back pill (`om-music-back`), the `om-greet` block (eyebrow, title, sub), and an `om-filter-rail` for whatever the page puts under the title.
- The API is content-shaped: `eyebrow`, `title`, `sub`, optional `back` (label + onClick), and `children` for the rail. The Dashboard passes its drag-to-reorder filter tabs as children; Collections passes its Edit toggle; Hidden passes its Lock button. The component does not know or care.
- Page wrappers stopped padding the top. `om-header` owns the 48px top spacing, so every title sits on the same baseline under the same sticky blur. The Settings title override (28px) is gone; one type scale.
- The playlist view's boxed hero (`om-pl-hero`) is not a page header and stays its own thing. Its back button reuses the same `om-music-back` class, so the affordance still matches.

### Consequences

- A header change (spacing, blur, type scale, a new slot) is one edit in one file, every page picks it up.
- New pages cannot drift: there is no second header pattern to copy from anymore.
- `om-colls-headrow`, `om-settings-head` and `om-music-head` rules are dead weight in the CSS and can be swept when convenient.
- The rail is a free-form slot, so a page can still ship a bespoke control row without forking the header. That is the escape hatch; the eyebrow / title / sub block itself is deliberately not customizable.

---

## ADR-015: Playlists are collections with a kind, and music lives on its own page

**Date:** 2026-06-11 · **Status:** Shipped · **Builds on:** ADR-005 (voice vs music split), ADR-004 (yt-dlp is the shared engine for remote media), ADR-012 (one cookie jar for every yt-dlp call), ADR-001 (define shared things once)

### Context

Music Experience V2 (OPNMMO-0023) needs playlists, a Music page, playlist ingestion from a single pasted URL, and a clean home feed. The tempting design is a parallel world: a `playlists` table, a `tracks` table, a music-specific player. That doubles every concern we already solved for memos and collections: linking, deletion, search, embedding, file serving, drag and drop.

### Decision

**No parallel world. Playlists are collections, tracks are audio memos, and one `kind` column keeps the two UIs apart.**

- `collections.kind` is `'standard'` or `'playlist'` (additive migration, NULL backfilled). `collections.source_url` records where a playlist came from, for provenance and a future re-sync.
- The collections API filters to `kind=standard` **by default**, so the sidebar, the collections page, and every picker hide playlists with zero frontend changes. The Music page asks for `kind=playlist` explicitly.
- Tracks are plain audio memos (`audio_kind='music'`) linked through the existing `memo_collections` table. Playlist order rides on the same `recency_at` stagger drag-to-reorder uses (track i gets `now - i` seconds).
- Ingestion is two explicit steps: a `--flat-playlist` probe (metadata only, capped at 100 entries because a YouTube Mix is infinite) behind a cheap URL-shape gate, then a per-track sequential download through the existing localize pipeline. **Saving a playlist is always a deliberate pick in the New Memo panel, never a default**, and downloading is opt-in (`download: false` keeps tracks remote, with per-track and download-all affordances later — like any music app).
- Progress is **derived state**: counts over per-track `localize_status`, computed by `GET /api/music/playlists`. No job table, no in-memory job registry; a server restart loses nothing, and failed tracks stay individually retryable.
- The home feed excludes playlist members server-side (unless a collection or an `audio_kind` is asked for explicitly). A hundred ingested tracks never flood All Memos; the Music page and the Music filter own them.
- The shared single-`<audio>` player (ADR-005) gains a queue (`playQueue` / next / prev, auto-advance on end, repeat-one wins). Playing a single track anywhere clears the queue — no hidden state.

### Consequences

- Every memo feature works on tracks for free: detail page, pin, delete-with-undo, search, thumbnail editing, drag onto a collection or playlist card (the same `col-` droppable namespace).
- Deleting a playlist deletes only the collection; the tracks stay in the library, consistent with collections everywhere else.
- The feed exclusion means a memo filed in BOTH a standard collection and a playlist is hidden from All Memos; accepted, the Music page shows it.
- `memo_collections` has no position column, so manual playlist reorder is deferred (order = ingest stagger).
- Embedded streaming of undownloaded YouTube tracks is not possible through the shared `<audio>` graph (cross-origin media silences the WebAudio analyser path); remote tracks open their memo instead, and the download chips are the music-app answer until a same-origin stream proxy exists.
---

## ADR-014: Ollama integration is resilient by construction: resolved models, prefixed embeddings, a live-only vector index

**Date:** 2026-06-10 · **Status:** Shipped · **Builds on:** ADR-001 (define shared things once), ADR-007 (one summarize predicate), ADR-008 (keep work off the hot path)

### Context

The AI layer looked wired up but failed quietly at every seam. Summarize returned a bare 500 on most memos. Ask Memo retrieved chunks that had nothing to do with the question. Nobody got an error message for any of it.

Five independent faults stacked:

1. **The configured chat model did not exist.** `DEFAULT_CHAT_MODEL=qwen2.5:7b` was never pulled. Every backend-initiated Ollama call 404'd, the API turned that into a 500, and the frontend logged it to the console and showed nothing.
2. **Embeddings were generated wrong for the embed model.** `nomic-embed-text-v2-moe` is trained with task prefixes (`search_document:` / `search_query:`). Without them, documents and queries land in different regions of the vector space and nearest-neighbour search returns near-noise. We sent raw text on both sides.
3. **The vector index kept ghosts.** Soft-deleting a memo never touched ChromaDB. 60 of 145 chunks belonged to deleted memos, so retrieval cited cards that 404 on click.
4. **Scoping was silently broken.** `search_similar` accepted `collection_id` and ignored it: collection chat searched the whole library. A multi-key Chroma `where` would also crash on current Chroma (needs `$and`).
5. **Context windows were silently truncated, twice.** Ollama defaults `num_ctx` to 4096 and drops the prompt tail without erroring, so long transcripts lost their second half. And 512-token chunks plus the nomic prefix overflow the embed model's own 512-token window, so chunk tails embedded as if they did not exist.

### Decision

**1. Models are resolved, never assumed.** Every chat/summary call goes through `OllamaClient.resolve_chat_model()`: explicit request → user's Settings default (`app_settings.chat_model`, persisted server-side) → env `DEFAULT_CHAT_MODEL` → any installed non-embed model. Matching is case-insensitive against `ollama list`. An explicit request for an absent model raises `OllamaModelMissing`, which the API maps to a 502 with the pull command in the message. The frontend shows that text inline (SummaryPanel error state, chat `error` SSE event) instead of swallowing it.

**2. Embedding calls carry the model's task prefixes.** `embedder.py` prepends `search_document:` at index time and `search_query:` at query time whenever the embed model is a nomic family member. Stored chunk text stays clean; the prefix exists only in the embedding input. Chunk size dropped to 384 tokens (overlap 64) so chunk + prefix fit the embed model's 512-token window.

**3. The vector index only ever holds live memos.** Soft-delete purges the memo's chunks; restore re-embeds in the background. `POST /api/maintenance/reindex` (Settings → Local AI → Rebuild) rebuilds everything with the current model and chunking and sweeps ghosts, for upgrades and embed-model changes. Search results additionally filter `is_deleted` on the SQL side as a belt-and-braces.

**4. Retrieval is scoped and thresholded.** `collection_id` resolves to that collection's live memo ids and filters with `$in`; multi-condition filters build a proper `$and`. Chunks beyond `RAG_MAX_DISTANCE` (cosine, default 0.80) are dropped. Zero surviving chunks short-circuits to an honest "nothing relevant in your memos" message instead of letting the model improvise over an empty context. Chat history now also rides along in RAG mode, so follow-ups work.

**5. The context window is explicit.** All chat calls pass `options.num_ctx` (`OLLAMA_NUM_CTX`, default 8192). Config loads from `backend/.env` by absolute path, so the dev server started from the repo root stops silently running on code defaults.

### Consequences

- A wrong or missing model degrades to the best installed one, and every Ollama failure reaches the user as readable text, never a silent console line.
- Retrieval quality is a property of the index. After changing `EMBED_MODEL`, run Rebuild; mixed-model vector spaces are garbage and nothing can fix them at query time.
- The default model is one server-side setting shared by every surface (Settings dropdown writes it, summaries and chat read it). Per-request overrides stay possible.
- Reindex is a heavy, Ollama-dependent endpoint; it stays manual (a Settings button), never automatic on startup.

---

## ADR-013: Custom appearance backgrounds are ingested server-side at full quality

**Date:** 2026-06-07 · **Status:** Shipped · **Builds on:** ADR-011 (the live appearance preview is the Settings hero), ADR-001 (define shared things once)

### Context

A custom background was captured client-side: the upload was downscaled to 1280px and re-encoded as a JPEG at 0.72 quality, then stored as a base64 **data URL in `localStorage`** (`tweaks.bgImage`). That was fine while the background was always blurred 64px, but it broke down once you could drop the blur to 0: the image showed soft and washed out. The deeper problem is the storage medium. `localStorage` caps around 5 MB for the whole origin, and a base64 photo inflates ~33%, so a real full-quality image cannot live there without risking a `QuotaExceededError` that corrupts the entire tweaks store. The downscale existed to dodge that limit, at the cost of quality.

### Decision

**Ingest the background server-side at full quality, and keep only its URL on the client.**

- The original bytes are stored under `DATA_DIR/background.<ext>` (one file; a replace with a different extension removes the old one). The active extension is recorded in `app_settings` as `bg_image_ext`.
- New routes: `POST /api/settings/background` (multipart, magic-byte image sniff so we trust content not filename, 10 MB cap), `GET /api/settings/background` (serves the file), `DELETE /api/settings/background`.
- The client stores only `tweaks.bgImage = "/api/settings/background?t=<ts>"` (a tiny string, cache-busted on replace). **Rendering is unchanged**: `applyTweaks` still sets `--bg-image: url(...)`, so the CSS path is identical whether the URL is a data URL or this endpoint.
- **Large-image seam.** Images over 10 MB route through `_lossless_compress_seam()`, an architecture placeholder that currently declines them with a clear message. No compressor library is added yet (per OPNMMO-0018); when compression lands, it slots into that one function. The prior 5 MB hard cap is raised to 10 MB so mid-size images go through now.
- **0% blur stays subtly treated.** At blur 0 the filter is genuinely `blur(0px)`, but the `saturate(120%)` and the dark-theme brightness dim remain, so cards stay legible over a bright photo. "0%" means no blur, not raw pixels.

### Consequences

- Backgrounds render at full quality, and `localStorage` holds a short URL instead of a megabyte data URL, so the tweaks store can never overflow on a background.
- The background now depends on the backend (it was purely client-side before); the dev and Docker proxies already route `/api` so this is transparent.
- There is exactly one background file on disk; no orphan accumulation.
- Images over 10 MB are declined until the compression seam is implemented.

---

## ADR-012: Restricted "Make it local" downloads use a user-supplied cookie jar, guided by an in-app walkthrough

**Date:** 2026-06-07 · **Status:** Shipped · **Builds on:** ADR-003 ("Make it local" is gated to remote, localizable media), ADR-001 (define shared things once, scope across the whole memo type), ADR-004 (yt-dlp is the shared engine for remote media)

### Context

"Make it local" downloads a remote video or audio source with yt-dlp so the memo survives the original being taken down. It runs on the server, anonymously. Age-restricted, private, and other login-gated sources refuse an anonymous request, so the download fails. Two things were broken for the user:

- **The detail-page embed also fails** for age-restricted YouTube, because the platform refuses to play those videos in an iframe. Nothing client-side can fix that.
- **The failure was a dead end.** The panel showed a generic "Download failed. The source may be private, region-locked, or unsupported by yt-dlp." with a bare **Try again** that would just fail the same way. A non-technical, local-first user had no path forward.

The real fix is the same one a browser uses: present the site with the cookies of a logged-in account. yt-dlp accepts a `--cookies` jar for exactly this. The open questions were where the jar lives, how the user supplies it without touching Docker or the filesystem, and how to be honest about the privacy trade-off.

### Decision

**Let the user hand openMemo a `cookies.txt`, pass it to yt-dlp for every remote fetch, and turn the dead-end failure into a guided, reusable walkthrough.**

**1. One provider-agnostic auth point.** A single `_cookie_args()` helper in `core/localize_media.py` returns `["--cookies", <path>]` when a jar exists, spliced into both the download and thumbnail yt-dlp calls. It is never per-host. Per ADR-001 this means it works for every video and audio provider at once (private Vimeo, member SoundCloud, and so on), not just YouTube.

**2. The jar is credentials, treated as such.** Stored at `DATA_DIR/yt_cookies.txt` (a Docker volume in the container deployment). It is **never returned over the API and never logged**; only a computed boolean `yt_cookies_present` is exposed on `GET /api/settings`. Upload (`POST`) and delete (`DELETE`) live under `/api/settings/cookies`, with Netscape-format validation, atomic writes, and a 5 MB cap (a full multi-site export is still tiny). It is git-ignored explicitly on top of living under `data/`.

**3. Failures explain themselves.** A new nullable `Memo.localize_error` column (PRAGMA-guarded additive migration) stores yt-dlp's last message. The UI keyword-matches it to tell a sign-in / age gate (cookies fix it) apart from a region-lock or an unsupported source, and clears it on retry and on success.

**4. The recovery is a reusable guide, not a one-off.** `MakeItLocalPanel`'s error branch now offers **Follow these steps** beside Try again, plus a softer "do you really want this one saved?" nudge. It opens `GuideModal`, a centered, fixed-height step popup driven by a `GuideId` in the store and mounted once via `GuideHost`, where steps are data and any step can render a live control. The first guide (`yt-cookies`) is six steps: why it failed, **how safe is this?**, install an exporter, sign in, export, and a final step that embeds a self-contained `CookiesUpload` (drag-drop, replace, remove). The same upload + guide are reachable from a Settings row.

**5. Privacy stance, stated plainly in the UI.** Everything is local. yt-dlp is a program on the machine, not a service. The only time a cookie crosses the network is yt-dlp's request to the video host, exactly as the browser does on play. There is no openMemo server to send anything to. The guide's "How safe is this?" step says this and steers the user to a throwaway account.

**6. Encryption at rest is deliberately deferred.** With no server and no user password, any decryption key must live on the same machine, so app-key encryption is obfuscation, not real secrecy, and DPAPI (the one genuinely OS-backed option) does not exist inside the Linux container we actually deploy. We chose honesty over theatre: plaintext under a git-ignored volume now, with file-permission hardening and optional encryption tracked as future work, rather than a false "unbreakable" claim.

### Consequences

- **Restricted and private downloads become recoverable** by a non-technical user, entirely in-app, no CLI or volume editing.
- **A reusable guide framework** now exists; future walkthroughs are a data array, not a new component.
- **Cookies are credentials sitting on disk.** Mitigated by: never logging or returning them, git-ignoring them, expiry being self-correcting (re-export), and explicit throwaway-account guidance. Not yet mitigated by encryption (see point 6) or tightened file permissions (tracked).
- **The embed wall remains** for age-restricted video; only the download path is unlocked, after which the local copy plays freely.
- **New schema column** `localize_error`; handled by the existing additive-migration list in `main.py`.

---

## ADR-011: Settings is a bento, and the live appearance preview is its hero

**Date:** 2026-06-06 · **Status:** Shipped · **Builds on:** ADR-001 (define shared things once)

### Context

The Settings page was a uniform two-column stack. Every card carried the same
width and weight, so nothing led the eye. Three problems:

- **The appearance live-preview was buried.** It is the feature I am most proud
  of (theme, accent, card style, layout, columns, background, all previewing
  live), but it sat as one busy little CTA row with three chips, the same size as
  "Max upload size". Low priority for a headline feature.
- **The stats row shifted the page.** Library counts rendered only after the
  fetch resolved, and the space was not reserved beforehand, so when the numbers
  arrived the whole page jumped down.
- **Cards left dead space.** A short card (Trash) next to a tall one (Uploads)
  stretched to match its grid row, leaving empty space below its content.

### Decision

**I rebuilt Settings as a bento: full-width feature blocks stacked over a true
masonry of the smaller cards.** Source order maps to reading order, and the
layout stays robust to variable content height.

**1. Appearance is the hero.** A full-width panel at the top with its own surface
(theme-aware), the user's accent as the only color, a large title, one clear
"Open live preview" CTA, and a mini window mock. It is the first thing on the
page now, not a footnote.

**2. Stats strip with reserved height.** Five number tiles always render. While
the fetch is in flight each shows a shimmer skeleton, so the row holds its height
from first paint and never jumps. Numbers fade in when they land.

**3. Masonry for the rest.** The functional cards (Profile, Local AI, Browser
extension, Files, Made by) flow in a CSS multi-column masonry. Short cards get
hugged by the next instead of stretching, so there is no dead space.
`break-inside: avoid` keeps each card whole. The class is `om-settings-masonry`
because `om-masonry` already belongs to the memo grid.

**4. Grouping.** Trash folded into the Files card as a row (it was a near-empty
card on its own). Data safety and the Danger zone sit side by side as a
half-width duo at the bottom, where destructive actions belong.

**5. Default model lives in Settings.** The Local AI card gained an in-brand
dropdown that sets the app-wide default chat model. It writes the persisted
`chatModel` in the app store, which every Ask and chat surface already reads
(ADR-001, one source of truth). No backend change, no new setting to keep in
sync.

**6. Creator preferences are marked, not forced.** In the live-preview panel, the
options I run openMemo with (Card Minimal, Layout Boxed, Player Big) carry a
small accent asterisk with a one-line key in my voice. A hint, never a default
override.

### Consequences

- The page leads with its best feature, and the appearance preview reads as the
  headline it is.
- No layout shift on load; the stats area is stable.
- Adding or removing a settings card is drop-in: it joins the masonry and packs
  automatically, with no column bookkeeping.
- The theme cross-fade works because the hero uses a solid `background-color`.
  The app's global theme transition animates `background-color`, not
  `background-image`, so a gradient hero jumped while the text faded. A solid
  color fades with everything else; a fixed `::before` sheen keeps the depth
  without changing between themes.
- One naming gotcha logged: `om-masonry` was already the memo grid's flex
  masonry, hence `om-settings-masonry` for the new multicol one.

---

## ADR-010: The full-bleed now-playing player is corner-anchored, with a shared volume engine and one-line marquee titles

**Date:** 2026-06-05 · **Status:** Shipped · **Builds on:** ADR-005 (audio is a first-class media experience; the sidebar hosts the now-playing player), ADR-001 (define shared things once)

### Context

I built the full-bleed music player (the inline card overlay `CardMusicPlayer`,
and the `big` sidebar player) on the textbook transport layout: a **centered**
white play button flanked by repeat (left) and pin (right), scrubber pinned to
the top. Three problems:

- **The center play button sat on top of the cover art**, the one thing a music
  surface exists to show. The transport row dominated the lower third.
- **The "big" sidebar player's close button escaped its container.** `.om-sb-player-big`
  had no `position`, so its `position:absolute` X resolved against an ancestor and
  rendered at the **top of the whole sidebar**, with an arrow's-length of empty
  space between it and the player it belonged to.
- **There was no volume control anywhere**, and titles truncated with a static
  ellipsis. Long track names ("Your Mind Will Disappear Into This…") were
  unreadable past the cut.

This is my app, not a stock media widget. There is no obligation to keep
play-in-the-middle-with-two-flankers. With code, the controls can go anywhere.

### Decision

**I redesigned the full-bleed player around the cover: corner-anchor the
transport, drop the scrubber to the bottom, add a shared volume engine and a
one-line marquee title.** This applies to both full-bleed surfaces (the inline
card player and the `big` sidebar player). The compact `small` sidebar player and
the audio card inherit the volume and marquee pieces but keep their row layout.

**1. Corner transport cluster.** Play is the primary control, a large disc in the
**top-right corner**. Pin and repeat are smaller satellites beside/below it
(`.om-card-player-sat` / `.om-sb-player-sat`). No centered button, so the cover's
center stays clear. The close X (sidebar `big` only) moves to the **top-left** so
it never collides with the cluster, and is anchored by giving `.om-sb-player-big`
`position:relative` (the bug above) and revealed on hover.

**2. Scrubber to the bottom.** The same scrubber component (elapsed · track ·
duration) moves to a bottom block, directly above the title row. Unchanged
markup, repositioned.

**3. One volume engine, every surface.** `AudioPlayerProvider` gains `volume`
(0..1, persisted to `localStorage`) and `muted`, applied to the single shared
`<audio>` and re-applied on each track load. `setVolume` (which clears mute when
dragged up) and `toggleMute` are exposed on the context, so the card player, both
sidebar players, and anything future stay in sync through one source of truth
(ADR-001), never per-surface `<audio>.volume` writes.

**4. The volume control is a deliberate, self-announcing affordance.** A
`VolumeControl` component renders an animated speaker icon + the title on the
bottom row. Clicking the icon mutes (icon → ✕). Hovering slides a slider out
**over the title in place**, lingering ~2s after the pointer leaves so it can be
grabbed. The resting icon **pulses every 15 seconds**: waves sweep 0→3→0 then
settle on the count that matches the current level (≤30% → 1 wave, ~50% → 2, high
→ 3). That tells the user *which* card is the one playing and reminds them the
control is there. Dragging the slider updates the wave count live.

**5. One-line marquee titles.** A `Marquee` component truncates to a single line
with an ellipsis at rest; on hover, if the text overflows, it slides left to
reveal the end then returns (a single pass, not a loop), at a constant reading
speed proportional to the overflow. Honors `prefers-reduced-motion`. I use it in
the player titles now; it is reusable on any card title.

**6. Theming.** Full-bleed controls are white-on-cover (the cover/scrim is always
dark enough). The slider and icon fall back to theme tokens only on the
non-tinted `small` sidebar player, which sits on a light surface.

**7. The aurora glow is untouched.** The cover-mood aurora behind the active music
card (ADR-005) is explicitly out of scope and unchanged.

**8. The detail page gets a hero player; the source widget is a collapsible
reference.** A music memo with cover art renders a large cover-forward "now
playing" card on its detail page (`MusicDetailPlayer`): the cover bleeds full-
bleed and a left→right mood-gradient *veil* fades it into the solid cover color
where the title / centered transport / scrubber sit (one image + a gradient, so
there is no side-by-side seam). Voice and cover-less audio keep the compact bar.
The live platform widget ("Listen on SoundCloud") gains a brand-glyph heading
that doubles as a **show/hide toggle**, and is **collapsed by default once the
track is local** (it is then only a secondary reference). Its redundant "Open
original" button is dropped, since the source link at the top of the page already
covers it.

**9. Music transcript is deferred to lyrics.** A song's "transcript" is its
lyrics, which need a dedicated provider (LRCLIB / embedded tags / lyrics.ovh, the
local-first set deferred in ADR-005). Until that lands, the transcript panel is
**hidden for music** (`audio_kind === 'music'`); voice (spoken word) keeps it.

### Alternatives considered

| Option | Why rejected |
|--------|--------------|
| **Keep centered play + two flankers** | Covers the artwork and reads like a generic widget. The whole point of a cover-first player is to show the cover. |
| **Fix the runaway close X with `margin`/flow tweaks** | The X escaped because its absolute parent was unpositioned; the correct fix is `position:relative` on the player, not fighting layout. |
| **A separate volume `<audio>` or per-surface volume state** | Breaks the one-shared-`<audio>` invariant (ADR-005) and drifts between surfaces. One engine value, read everywhere (ADR-001). |
| **Always-looping ticker title** | More motion, more distracting; a single hover pass reveals the full title without turning the grid into a ticker wall. |
| **Static volume icon** | Misses the chance to signal which card is playing and that the control exists; the 15s pulse is the affordance. |

### Consequences

- New shared pieces: `Marquee.tsx`, `VolumeControl.tsx`; `volume`/`muted`/
  `setVolume`/`toggleMute` on the audio context. Volume persists across sessions.
- `CardMusicPlayer` and the `big` sidebar player are restructured to the corner
  cluster + bottom block; the `small` player gains a volume button + marquee
  title.
- The active music card's hover actions shift to the **top-left** so they clear
  the play cluster.
- The `big` sidebar player's close button is anchored to the player and
  hover-revealed.
- Preserves ADR-005 (one `<audio>`, sidebar player, aurora) and ADR-001 (single
  source for the volume value and the marquee/volume components).
- New `MusicDetailPlayer` (detail hero). The detail source widget is collapsible
  and collapsed-by-default once local; the music transcript panel is hidden
  pending lyrics, replaced by a togglable `MusicDescription` (the source's own
  description, tracklist/timestamps/notes, which is not a transcript). Related
  Memos is temporarily hidden on the detail page (UX revisit, code retained).
- New `audio_artist` column + `mutagen` dep: artist read from an uploaded file's
  tags (any format) at ingest; shown in the hero (and OS media metadata) only
  when a real tag exists, never the source domain.
- The hero veil/sizing is driven by CSS vars with shipped fallbacks; a "Gradient"
  tab in the existing DEV panel (`src/dev/DevPanel.tsx`) tunes them live via
  `--dev-*` on `:root` (DEV-only, production untouched). Tuned/shipped behavior:
  - **Mood brightness is theme-aware and animated.** Applied as a
    `filter: brightness()` on the veil (100% light, **50% dark**), not a gradient
    color-mix, because a gradient `background` can't transition but a filter can.
    The value is set **concretely per theme** (dark base `0.5`, `[data-theme="light"]`
    overrides to `1`) rather than through a flipping CSS var, so the change
    reliably triggers the `transition: filter` and cross-fades instead of jumping.
  - **Cover width follows the artwork aspect.** A 16:9 video thumbnail (e.g. a
    localized YouTube track) gets an 80% panel; square music art (uploaded file,
    SoundCloud) gets 40%. Measured from the image, set per-memo via `--cover-w`,
    and the width change is animated (`transition: width`) so it doesn't jump
    between memo types.
  - The hero's pill controls (repeat, volume) get a `backdrop-filter` blur behind
    them so they read over busy artwork.
  - The brightness crossfade required adding `filter` to the
    `.om-app.theme-transitioning *` transition allow-list. That rule sets
    `transition: ... !important` for the 3s theme-swap window, and omitting
    `filter` made the veil snap; with it, the dim eases across the swap.
- **Hero loads as one unit.** `MusicDetailPlayer` holds `opacity: 0` until the
  cover image has loaded and its aspect is known, then fades in, so the panel
  width settles (40↔80) while hidden and nothing pops in piecemeal.
- The detail meta-row source chip (`.om-source`) gained a hover state.
- The marquee `auto` mode loops slowly (duration scales with overflow) on the
  active now-playing surfaces; non-active titles still scroll on hover.
- **Not addressed here:** the lyrics provider itself; extending the marquee to
  *every* card type (follow-up); a volume gesture on the collapsed mini-player.

---

## ADR-009: Make the whole UI responsive in place, one codebase that adapts every page from desktop to mobile

**Date:** 2026-06-04 · **Status:** In progress (plan: [`.claude/plans/mobile-responsive-adr009.md`](../.claude/plans/mobile-responsive-adr009.md)) · **Relates to:** ADR-006 (sidebar is a fixed three-zone column), ADR-005 (the sidebar hosts the now-playing player), ADR-008 (keep work off the request/render hot path), ADR-001 (define shared things once, never scatter)

> **Full implementation plan + live status live in [`.claude/plans/mobile-responsive-adr009.md`](../.claude/plans/mobile-responsive-adr009.md).** This ADR is the high-level record; the plan file has the per-page table, file:line map, build-order checklist, blind-spots, and the commit log. **If you change any frontend layout, read the "Rules for every frontend change" section of that plan so the change stays responsive.**

### Context

OpenMemo was built desktop-first; no page is designed for a small screen. The shell (`.om-app`) is a fixed-rail + flexible-`.om-main` flexbox that never collapses, and the only `@media` rules are scattered one-off patches (Settings 1100px, Ask 1000px, detail 720px) — magic numbers duplicated across CSS and JS. On a phone every page breaks its own way: the rail eats the screen, the feed never drops below 2 columns, the sidebar player clips (the "drop to 90% zoom" workaround), and modals/FAB ignore the notch. Two constraints shape the fix: (1) the scattered breakpoints must be unified, not added to; (2) the desktop designs are still changing (esp. MemoDetail), so mobile must ride the *same* components, never a hand-copied snapshot.

### Decision

**Make every existing page responsive in place: one codebase, no separate mobile version, one shared set of breakpoints.** Same components on every screen, re-laid-out by width — so when a desktop design changes later, its mobile version changes with it for free. Works on iOS Safari + Android Chrome; not a second app to keep in sync.

One breakpoint scale, defined once and read by both CSS tokens and a single-`matchMedia` `useBreakpoint()` hook:

| Token | Width | Mode |
|-------|-------|------|
| `sm` | ≤ 640px | **Phone** |
| `md` | 641–1024px | **Tablet** |
| `lg` | > 1024px | **Desktop** (today's layout) |

Eight decisions (detail + file map in the plan file): (1) one breakpoint set; (2) sidebar → off-canvas drawer below `lg` over a tap-to-dismiss scrim, opened by a hamburger in a slim mobile top bar; (3) logo → home everywhere, collapse moves to the chevron only; (4) dashboard feed → 1 column on phones; (5) sidebar player → fluid (`min-width:0` + `clamp` + wrap), never clips, on every screen; (6) every other page reflows to a single readable column, with "main + side panel" pages sharing one two-pane helper (beside → slide-over → sheet); (7) modals/panels/FAB go mobile-native (bottom sheets, `viewport-fit=cover`, `env(safe-area-inset-*)`); (8) touch first-class (Lenis off on touch, ≥44×44px targets).

### Alternatives considered

| Option | Why rejected |
|--------|--------------|
| **Separate mobile version (second component set / route tree)** | Doubles work and drifts — every desktop change redone twice. The goal is the opposite: change a page once, both sizes follow. |
| **Hand-tune each page's mobile CSS against current markup** | Couples mobile to layouts still changing (esp. MemoDetail); breaks at the next redesign. Reflow by role through a shared helper instead. |
| **Narrower static rail on phones** | A fixed rail at any width still steals scarce phone space. Off-canvas frees the full width. |
| **Full-bleed `100vw` drawer** | No visible dismiss target; reads as a page change. `min(86vw,320px)` over a scrim keeps "tap to close". |
| **Phone-only media query for the player crop** | The clip also happens under desktop zoom; fix the sizing (`min-width:0` + `clamp` + wrap) so both are covered. |
| **New `max-width` literals per component** | Exactly the drift this ADR removes. One token scale, read by CSS and the hook. |

### Consequences

- **New shared pieces:** breakpoint token set (CSS) + `useBreakpoint()`/`useIsMobile()` hook (JS) as the one source of truth; a mobile top bar + drawer scrim; a two-pane helper for "main + side panel" pages; `mobileDrawerOpen` state reusing the store's already-present-but-unused `sidebarOpen`/`toggleSidebar`.
- **Desktop redesigns carry to mobile automatically** for anything built from the shared helper + hook — the explicit safety net for the MemoDetail rework and anything after.
- **Player crop fixed at the root**, so the 90%-zoom workaround is gone on every screen.
- **Preserves ADR-005/006** (player internals, three-zone sidebar) and **ADR-008** (one `matchMedia` subscription, drawer animates with `transform`, no resize thrash).
- **Owner override (2026-06-13):** the mobile drawer is **full-screen (100vw)**, not the `min(86vw,320px)` scrim originally chosen above — the owner wants the whole screen on a phone, with a prominent close button + top-bar logo→home for dismissal. The big now-playing player is also forced as the **mobile default** regardless of the `playerSize` appearance pref. Do not "correct" these back to the original table.
- **Owner override (2026-10-09):** below `lg` the card style is always **Minimal**, the same way the big player is forced. The appearance panel does not exist on mobile, so no phone ever chose a style. The saved desktop choice is untouched.
- **iOS Safari viewport rules (2026-10-09).** iOS 26 Safari and Comet draw the page under their floating bottom bar, so below `lg` the shell is `100lvh` (the whole screen) and `--toolbar-h` (`100lvh - 100dvh`, 0 where nothing floats) is added back as scroll padding so the end of a list scrolls clear of the bar. Fixed full-screen layers (background, grain, veil, drawer, scrim) sit on the layout viewport, which ends at the bar, so each drops its `bottom` by `--toolbar-h`. Never put `overflow: hidden` on `body`: it clips the shell at the bar and brings the band back. Bottom sheets sit on `--kb-inset` / `--vv-height` from `lib/keyboardInset.ts`, because the keyboard shrinks the visual viewport but leaves `position: fixed; bottom: 0` pinned behind it.
- **Owner override (2026-10-09, 2):** a phone (below `lg` with a coarse pointer) starts on the **Fractal Maze** preset with its accent and theme, plus minimal cards, applied once per browser by `withMobileDefaults` so the drawer's theme toggle keeps working. One column fills the phone width (`.om-masonry-grid` uncapped below `lg`).
- **Status: in progress.** Build order, checklist, and what has actually landed are tracked in the plan file's commit log — not duplicated here.

---

## ADR-008: Performance is a request-path discipline. Never block the event loop, index for scale, keep liveness dependency-free

**Date:** 2026-06-04 · **Status:** Shipped · **Relates to:** ADR-002 (Ollama + headless browser ship inside the API image)

### Context

The home page sat on "Loading Memos…" for ~15s with only ~60 memos, and the
library is meant to grow into the thousands. The instinct was "the database will
not scale." Measurement said otherwise: the memo query was always ~0.5s. Two
unrelated blocking calls on the request path were the real cause, and both are
structural lessons worth recording.

1. **A synchronous filesystem walk froze the event loop.** The sidebar loads on
   every page and called `/api/stats`, which walked the entire `files/` directory
   (1.1 GB, slow over a Docker-for-Windows bind mount) with `Path.rglob()`
   **synchronously inside an `async def`**. uvicorn runs one event loop; a
   blocking call with no `await` stalls *every* concurrent request. So the fast
   `/api/memos` query queued behind a ~20s walk it had nothing to do with. The
   symptom looked like a slow memo load; the cause was an unrelated stats
   endpoint freezing the shared loop.

2. **Ollama was coupled to API liveness.** The container healthcheck hit
   `/api/health`, which probed Ollama with a 10s connect timeout, every 10s. A
   local LLM is optional: memos, search (FTS5), and browsing all work without it.
   But a down Ollama marked the whole API unhealthy and added a ~13s stall to the
   Settings page, plus ~8.6k pointless probes a day.

The reference checklist that prompted this (connection pools, indexes, N+1,
pagination, `SELECT *`) is generic Postgres-at-scale advice. Most of it did not
apply: this is a single-user local SQLite app, the list query already paginated
(`limit 50`) and already used `selectinload` (no N+1). The actual failure modes
were different, and naming them is the point of this record.

### Decision

Treat the request hot path as a shared, latency-sensitive resource. Five rules:

1. **Never run blocking work directly in an async handler.** Filesystem walks,
   synchronous DB drivers, heavy CPU, and subprocess calls go through
   `asyncio.to_thread` (or a background task). The single event loop is shared by
   every concurrent request; one un-awaited blocking call is a *global* stall,
   not a local one. `/api/stats` storage sizes now run via `asyncio.to_thread`.

2. **Expensive or rarely-needed data is opt-in and cached, off the default
   path.** Storage sizes became `?include_storage=true` (only the Settings page
   asks), computed in a thread and cached 60s. The sidebar's per-page call
   returns cheap `COUNT`s only. A page must never pay for data it does not render.

3. **Index every column the feed filters or sorts on, now, for thousands.**
   SQLite with no indexes is a full scan per query: fine at 60 rows, painful at
   thousands. Indexes are created idempotently on startup
   (`CREATE INDEX IF NOT EXISTS`), consistent with the no-migration-framework
   convention. The feed index matches the exact default query:
   `memos(is_deleted, recency_at DESC, created_at DESC)`, plus `memos(type)`,
   `memos(workspace_id)`, and `memo_collections(collection_id)` for the
   collection-filter join.

4. **Liveness is dependency-free; external dependencies are probed on demand,
   briefly, and cached.** `/api/ping` returns 200 with no external call and is
   what the container healthcheck uses, so an optional dependency can never mark
   the core API unhealthy. Ollama reachability is a separate concern, reported
   only by `/api/health` (Settings only), with a ~1.5s timeout and a 15s result
   cache. No background polling: lazy plus a short cache beats a timer that
   re-adds the probe noise I just removed.

5. **SQLite is the correct datastore for a single-user local app.** "Set up a
   connection pool" is the wrong lesson here: there is one user and one writer.
   The real bottlenecks are blocking the event loop and missing indexes, not
   connection exhaustion. I design for *this* app's shape, not a generic
   multi-tenant web service.

### Alternatives considered

| Option | Why rejected |
|--------|--------------|
| **Move to Postgres + a connection pool** | Solves a problem this app does not have (concurrent multi-user connection exhaustion). Adds an external service to a local-first app. SQLite is correct for single-user; the fixes were loop-blocking and indexes. |
| **Keep storage sizes always-on in `/api/stats`, just make the walk faster** | The walk is inherently slow over a Windows bind mount and grows with the library. Any synchronous version still risks the loop. Opt-in + threaded + cached removes it from the hot path entirely. |
| **Background-poll Ollama every N seconds and cache the status** | Re-adds the exact timer noise (and log spam when down) I was removing. Lazy on-demand + a 15s cache gives fresh-enough status only when someone is looking. |
| **One `/api/health` for both liveness and Ollama status** | Conflates "is the API up" with "is the LLM up". A down optional dependency must never fail the container healthcheck or block the UI. Split into `/api/ping` (liveness) and `/api/health` (dependency status). |
| **Add indexes only once the library actually hits thousands** | They are idempotent and near-free at small scale. Waiting means the first slow day is a surprise; pre-indexing is cheap insurance. |

### Consequences

- Measured on real data (85 memos, 1.1 GB files): `/api/stats` 20s to 0.27s;
  `/api/memos` stays ~0.38s even while the storage walk runs in a thread (the
  loop is no longer frozen); `/api/health` with Ollama down 13s to 1.5s cold and
  0.2s cached; `/api/ping` 0.2s. The home page goes from ~15s to sub-second.
- New endpoint `/api/ping` (liveness). The Docker healthcheck points at it.
- `/api/stats` gains an `include_storage` flag; Settings passes it, the sidebar
  does not. Frontend `systemApi.stats(includeStorage?)`, and the sidebar
  `queryFn` is wrapped so React Query's context object is not passed in as a
  truthy flag.
- Startup creates feed indexes idempotently. No migration framework; consistent
  with the existing PRAGMA-guarded `ALTER`s.
- `OllamaClient.health_check()` is now a fast, cached probe (short timeout, 15s
  TTL, single host loop) rather than a double-probe with a 10s connect timeout.
- A reusable rule for new endpoints: if a handler touches the filesystem, a
  subprocess, or anything that can block, it goes through a thread; if it hits an
  external service, it gets a short timeout + a cache and never gates liveness.
- Shipped in PR #36 (squash-merged to `main`); changelog 2.2.0.

---

## ADR-007: AI Summary eligibility is one predicate, gated by memo type and audio kind (music excluded)

**Date:** 2026-06-03 · **Status:** Shipped · **Builds on:** ADR-001 (systematic per-type, centralized), ADR-003 (eligibility-predicate pattern), ADR-004 (where summary was born), ADR-005 (voice vs music split)

### Context

On-demand AI summary shipped inside ADR-004 as a *subsection* of the transcript
work ("On-demand, multi-mode summary"). That was the wrong home, and it left a
gap: unlike "Make it local" (ADR-003), summary never got an **eligibility
decision**. Its only gate, at both render sites, was *"does the memo have
text?"*:

- Frontend (`MemoDetail.tsx`): `{!isEditing && memo.content_text && <SummaryPanel/>}`
- Backend (`memos.py` `/summary`): `if not memo.content_text: raise 400`

So **any** memo carrying `content_text` showed the panel, including **music**.
A music memo with a pulled/transcribed track (or any text in `content_text`)
rendered an "AI Summary" with Timestamp/Insights/Essay modes. Summarizing a
song's transcript or lyrics is meaningless; the reported symptom ("AI Summary
shows where it shouldn't, e.g. a music memo") is the direct result of summary
never having an eligibility predicate the way every other capability does.

This is the same disease ADR-003 cured for "Make it local" (a panel appearing on
types where it has no meaning), left untreated for summary. ADR-005 already gave
me the exact tool to fix it cleanly: the `voice` vs `music` axis.

### Decision

**AI Summary eligibility is a single predicate, gated by memo type and (for
audio) the `audio_kind` sub-kind. Summary is NOT a property of transcript: it
applies to any text-bearing memo, so it gets its own ADR and its own
predicate**, mirrored on both ends so the API refuses exactly what the UI hides.

**1. One predicate, two mirrors, one editable type set.**

- Frontend: `canSummarize(memo)` in `lib/media.ts`, reading an exported
  `SUMMARIZABLE_TYPES` set.
- Backend: `can_summarize(memo)` in `core/classify.py`, reading a
  `SUMMARIZABLE_TYPES` set; consulted by the `/summary` endpoint.

Each is `has-text AND type-is-summarizable AND not-music`. Changing *which types*
qualify is a one-line edit to the set on each end. I wired it that way
deliberately so I can flip the policy fast without touching render logic.

**2. Music is always excluded; voice is always eligible.** The exclusion keys off
ADR-005's `audio_kind`: `music` (uploaded file or linked SoundCloud/Bandcamp/…)
never summarizes; `voice` (spoken-word mic recording) does. The frontend reuses
`isMusic(memo)`; the backend reuses `derive_audio_kind(memo)`. No new heuristic.

**3. Eligibility matrix.**

| Memo type | Summary? | Why |
|-----------|----------|-----|
| `video` | ✅ | transcript / platform description |
| `audio` · **voice** | ✅ | spoken word, summarizes like a talk |
| `audio` · **music** | ❌ | a song; transcript/lyrics aren't a summarizable argument |
| `article` / `link` | ✅ | extracted page text |
| `document` / `file` | ✅ | extracted text content |
| `code` | ✅ | a plain-language overview of a source file is useful |
| `note` | ✅ | low value (self-authored) but harmless; kept for now |
| `image` | ✅ (auto-skips) | no `content_text`, so `canSummarize` is false anyway |

The set currently admits **all text-bearing types except music**: the minimal
change that fixes the bug while removing nothing the user relies on. The set is
the lever for tightening later (e.g. dropping `note`).

**4. Mode availability is unchanged and now consistent.** `timestamp` mode stays
offered only for `video`/`audio`; since music can no longer reach the panel, the
only audio that gets timestamp mode is voice, whose transcript carries the inline
`[mm:ss]` markers the mode depends on (ADR-004). No mode can be requested for
content that lacks its prerequisite.

### Alternatives considered

| Option | Why rejected |
|--------|--------------|
| **Keep the `content_text`-only gate** | The root bug: "has text" is not "is summarizable". Music has text; it still must not summarize. |
| **Hardcode `type !== 'audio'`** | Wrong: it would kill summary for *voice* memos (spoken word, the ideal summary target) while a future music-only carve-out would still be scattered. The axis is voice/music, not the audio type. |
| **Scatter the type checks at each render site** | Violates ADR-001/ADR-003: gates drift. One predicate per end, read everywhere. |
| **Frontend-only gate** | The API would still summarize music if called directly; defense-in-depth and parity with the existing `content_text` backend check argue for mirroring. |
| **Leave it folded under ADR-004** | The omission of an eligibility decision is *why* the bug existed. Summary spans articles/links/docs, not just transcripts, so it earns its own record. |

### Consequences

- The reported leak is structurally impossible: a music memo can never render the
  AI Summary panel, and the `/summary` endpoint 400s if called for one.
- New predicates `canSummarize` / `can_summarize` join `canMakeLocal` /
  `canTranscript` as the family of single-source eligibility gates.
- Which types qualify is one editable set per end: quick to change, by design.
- Voice memos keep summary; nothing else text-bearing loses it.
- **Adjacent, not addressed here:** music is still *transcribable*
  (`canTranscript` admits all audio). Transcribing a song is the same kind of
  mismatch; a follow-up may gate transcription by `audio_kind` too. ADR-005
  already defers real lyrics support to its own track.

---

## ADR-006: Sidebar is a fixed three-zone column; only the collections list scrolls

**Date:** 2026-06-03 · **Status:** Shipped · **Relates to:** ADR-005 (the sidebar hosts the now-playing player)

### Context

The sidebar was a single flex column with `height: 100vh; overflow-y: auto`: the
**whole** sidebar was the scroll container. That made bottom-anchored elements
(the foot, and after ADR-005 the now-playing player) behave as scrolling content,
not pinned sections. Pinning them with `margin-top: auto` "worked" but, in a column
flex, auto margins absorb **all** remaining free space, so a large empty gap opened
above the player whenever the content was short (the common case). A coding-agent
handoff (`sidebar-handoff.md`) diagnosed this precisely.

Separately, the desired behavior is that **only the collections list scrolls**:
search, primary nav, the Pinned section, and the "Collections" header should stay
fixed, not scroll away with the list.

Lenis smooth-scroll is bound to `.om-main` (the routed content), **not** the
sidebar, so the sidebar scrolls natively; Lenis does not hijack it.

### Decision

Model the sidebar as a **fixed-height, non-scrolling flex column** with explicit
zones, and put scrolling on exactly one inner element:

| Zone | Elements | Scroll? |
|------|----------|---------|
| Top (fixed) | brand head · search · nav · Pinned section · Collections header | no |
| Middle (the only scroller) | `.om-sidebar-scroll` → the collections list | **yes** |
| Bottom (fixed) | `SidebarPlayer` · foot (theme + avatar) | no |

- `.om-sidebar` is `height: 100dvh; overflow: hidden`; it never scrolls itself.
- `.om-sidebar-scroll` is `flex: 1 1 auto; min-height: 0; overflow-y: auto` and is
  **always rendered** (even collapsed, where it's empty) so it owns the flexible
  space and naturally pins the player + foot to the bottom, with **no `margin-top:auto`**.
- The "Collections" header is a standalone fixed row above the scroller; only the
  list rows scroll under it.
- `data-lenis-prevent` is set on the scroller defensively, though Lenis is scoped
  to `.om-main` and does not touch the sidebar today.

### Alternatives considered

| Option | Why rejected |
|--------|--------------|
| **Keep the whole sidebar scrollable + `margin-top:auto` on the player/foot** | Auto margins eat all slack → large empty gap above the player; the reported bug. |
| **Scroll the entire middle (nav + pinned + collections)** | Search/nav/Pinned/labels scroll away. I want them fixed; only the collection list should move. |
| **`position: fixed` player pinned to the viewport** | Introduces overlap + width/offset compensation against the animated-width sidebar; brittle. |

### Consequences

- Player + foot stay visually pinned to the bottom with no gap, expanded or collapsed.
- Only the collections list scrolls; everything else is fixed.
- New classes: `.om-sidebar-scroll`, `.om-collections-head`. `.om-sidebar` loses its
  own scroll. No JS layout math, pure flexbox.

---

## ADR-005: Audio is a first-class media experience. Voice vs music split, local-first pull-first player

**Date:** 2026-06-03 · **Status:** Shipped · **Builds on:** ADR-001 (whole-type scope), ADR-003 (tiered capture), ADR-004 (non-destructive transcript)

### Context

Audio was the runt of the media types. Three different things all collapsed into a
single undifferentiated `type: 'audio'`:

1. **Voice memos:** mic recordings made in-app (spoken word, transcribe-on-save).
2. **Uploaded music:** a local `.mp3` / `.flac` / `.wav` the user dropped in.
3. **Linked music:** a track pulled from SoundCloud / Bandcamp / Mixcloud / Audius.

Nothing in the schema told them apart, so every render site had to guess from a
fragile filename heuristic (`title LIKE 'Voice memo%'`). That blocked any
treatment that should apply to *music but not voice* (cover art, an album-style
player, ambient glow) or *voice but not music* (the waveform the user explicitly
loves). Playback itself was a top-right pill (`HeaderAudioPlayer`) bolted onto the
app shell, with no presence in the sidebar where the rest of the app's navigation
lives, and no way to tell what was playing once the player was dismissed.

Two latent bugs made linked audio actively hostile:

- **Bug 1: audio hosts mistyped `video`.** SoundCloud/Bandcamp/Mixcloud live in
  the extractor's `_VIDEO_DOMAINS` (yt-dlp pulls them like any other site). When
  yt-dlp's metadata probe *failed* at save time (rate-limit, transient network, a
  momentary host change, all common for SoundCloud), `extract_video` fell back to
  a hardcoded `type = "video"`. A `video`-typed SoundCloud memo has no inline
  player (it is not in the video embed registry) and every audio render path is
  gated on `type === 'audio'`, so the detail page rendered **nothing**: a dead
  end produced by a transient hiccup, affecting *every* audio host, not one.

- **Bug 2: the live platform embed was hidden whenever auto-download was on.**
  The SoundCloud/Mixcloud widget ("listen at the source") only rendered when
  `localize_status` was unset, i.e. auto-download OFF. With auto-download ON (the
  default), the user never got the live reference, and a `localize_status: done`
  state that somehow lacked a `file_path` fell through every branch to nothing.

### Decision

Promote audio to a first-class, deliberately designed experience, modeled on
**two orthogonal axes** so I never again conflate distinct concerns:

| Axis | Field | Drives |
|------|-------|--------|
| **Kind** | `audio_kind` ∈ {`voice`, `music`} | *Behavior*: waveform vs cover art, inline card player, ambient glow |
| **Origin** | `file_path` (local) vs `source_url` (remote) | *Playback path*: the `<audio>` engine vs platform iframe |

**1. `audio_kind` is an explicit column, set at ingest, read through one predicate.**
The mic recorder posts `audio_kind=voice`; every other audio (uploaded file or
linked pull) defaults `music`. A PRAGMA-guarded migration backfills existing rows
(`title LIKE 'Voice memo%'` and no `source_url` → `voice`, else `music`). The
frontend reads it through a single `audioKind(memo)` predicate in `lib/media.ts`
(with the same heuristic as a fallback for un-migrated rows). No scattered `if`s.

**2. The player is local-first and pull-first.** The engine is one shared HTML5
`<audio>` element (in `AudioPlayerProvider`, survives navigation). It can only
play a real media resource the browser can load: a local file at
`/api/memos/:id/file`. Platform "embeds" (`w.soundcloud.com/player/…`) are *whole
web pages*, not streams; the real stream URLs are signed and CORS-locked, so
`<audio src>` can never point at them. Therefore **linked audio must be pulled to
a local file (yt-dlp) before the player can touch it.** Auto-download (default ON,
already wired in `ingest.py`) makes this invisible: a saved SoundCloud link
localizes in the background and *upgrades itself* into the rich player within
seconds. Until then, and whenever a host is unpullable or auto-download is off,
the platform **iframe is the graceful live-reference fallback**, never a dead end.

**3. Classification knows audio hosts (Bug 1 fix), centrally.** A single
`AUDIO_HOSTS` set (backend) is consulted by both `extract_video`'s failure
fallback and `derive_memo_type`: a known audio host classifies `audio` **even when
yt-dlp fails**. The frontend mirror is `lib/audioPlatforms.ts`: a registry of
host → brand glyph + embed URL + can-localize, exactly parallel to the video
`lib/platforms.ts` (ADR-001). Card, detail, and player all read the registry; a
new audio host is added in one place.

**4. Remote audio never dead-ends (Bug 2 fix).** The detail page always offers a
listen path for a remote audio memo: the live platform embed (when the registry
has one) plus "Make it local", independent of `localize_status`. A localized memo
plays its local file *and* still exposes the source embed as a reference.

**5. The player lives in the sidebar, and music gets the full treatment.**
`HeaderAudioPlayer` (top-right pill) is removed. A `SidebarPlayer` sits in the
sidebar foot: cover, title, subtitle, scrubber, and a transport of
**repeat-one · play/pause · pin** (the single-item focus replaces next/prev; no
queue yet). When the sidebar is collapsed it shrinks to a cover thumbnail with a
progress ring so "something is playing" survives the tuck-away. Two treatments are
**music-only** (gated on `audioKind === 'music'`), leaving voice memos exactly as
they are (waveform tile + button, which users love):

- **Inline card player:** the active music card flips to an in-card player via
  an absolute overlay (the delete-confirm `om-card-confirm` mechanism) **at the
  card's existing size, no resize, no cover zoom**, so the grid never jumps. The
  cover stays crisp; a bottom→top gradient (cover-mood tint + a backdrop blur
  masked to the lower zone, "blur behind the controls") carries the transport +
  title. An earlier version that zoomed/blurred the whole cover was rejected as
  jumpy.
- **Cover-mood tint:** both players (and the aurora) are tinted to the artwork's
  dominant color, extracted client-side with a tiny canvas in `lib/coverMood.ts`
  (no dependency; covers are same-origin so the canvas is never tainted; failure
  falls back to theme tokens). White controls over the mood color, like a proper
  now-playing surface.
- **Aurora glow:** a faint aurora-borealis halo behind the playing music card,
  tinted from the cover mood, bleeding just past the card edge. Two color blobs on
  `::before`/`::after` drift independently (coprime periods, opposite directions)
  under a heavy blur, so it shimmers organically and never visibly loops. (A
  single radial *mask* was tried first; it faded to transparent before the card
  edge and hid the whole ring.) Honors `prefers-reduced-motion`.

**5a. The OS media keys drive the player (Media Session API).** The shared engine
registers `play`/`pause`/`seek*` handlers on `navigator.mediaSession` and publishes
`MediaMetadata` (title / artist / cover) per track, so the keyboard play/pause key
and the lock-screen / notification transport control playback and show the artwork.

**5b. The sidebar is a fixed three-zone column.** `.om-sidebar` is
`height:100dvh; overflow:hidden` (it does **not** scroll); only a middle
`.om-sidebar-body` scrolls (nav / pinned / collections); the now-playing player +
foot are the non-growing bottom zone. This pins the player to the bottom with no
`margin-top:auto` gap (auto margins in a column flex absorb all free space, and
the previous approach left a large void above the player).

**6. Lyrics are explicitly deferred** (documented in the roadmap, no code).
Future work, free sources only (local-first): **LRCLIB** (open synced-lyrics API,
no key), embedded ID3 `USLT`/`SYLT` tags read from uploaded files, `lyrics.ovh`
as a plain-text fallback. No paid lyrics API, ever.

#### Scope boundary: video

The sidebar player drives the **audio engine** (music + voice). Video plays as an
iframe embed in the lightbox/detail and has no persistent surface to relocate
into the sidebar without reloading (and stopping) playback. A video "now playing"
/ picture-in-picture surface is a separate, larger build, deferred to the roadmap.
Audio ships first; video follows.

### Alternatives considered

| Option | Why rejected |
|--------|--------------|
| **Proxy the SoundCloud Widget API** (control their iframe via postMessage) | Per-provider (Bandcamp/Mixcloud have weak/no equivalent); fragments the one-engine model into "some `<audio>`, some iframe-proxied"; no unified scrubber, no cover art, **no aurora** (it is their chrome); cross-origin postMessage is flaky. Clean beats clever; local-first wins. |
| **Split `audio` into separate `voice` and `music` memo types** | A bigger migration that breaks every `type === 'audio'` gate (`canMakeLocal`, `canTranscript`, `derive_memo_type`). A sub-kind keeps the audio type cohesive and satisfies ADR-001 (one type, provider/variant differences centralized), at far lower blast radius. |
| **Keep deriving voice vs music from the filename** | Fragile: breaks on rename, on non-English titles, on any uploaded track literally named "Voice memo…". A real column is the single source of truth. |
| **Leave the player in the header** | The sidebar is where navigation + pinned items live; a collapsed-sidebar now-playing cue is impossible from a top-right pill; and the inline-card / aurora story wants the player conceptually "inside" the library, not floating over it. |
| **Stream linked audio directly in the `<audio>`** | Impossible for the platforms that matter: their stream URLs are signed + CORS-locked. Pull-first is not a preference, it is the only correct path; auto-download hides the cost. |

### Consequences

- New column `audio_kind` (migration `backend/migrate_audio_kind.py`,
  PRAGMA-guarded ALTER + backfill). Exposed in the memo API + `Memo` TS type.
- New `lib/audioPlatforms.ts` registry; `audioEmbed` moves there. Adding a host
  (e.g. Audius) lights up card glyph + detail embed + player simultaneously.
- A transient yt-dlp failure can no longer turn a SoundCloud memo into a dead
  `video` page; audio hosts are structurally `audio`.
- Remote audio always has a listen path (live embed and/or local file): the
  reported "play button leads to a page with nothing" is structurally impossible.
- `HeaderAudioPlayer` is deleted; `SidebarPlayer` replaces it. The shared engine
  gains repeat-one state.
- Music cards gain an inline player + aurora; voice cards are untouched.
- Repeat-one + pin replace next/prev; a real queue/playlist is future work.

---

## ADR-004: Transcript extraction is decoupled from file capture (non-destructive, caption-first)

**Date:** 2026-06-03 · **Status:** Shipped · **Supersedes:** the transcript portion of ADR-003

### Context

ADR-003 modeled "Make it local" as a single tiered action keyed off memo type,
with three download modes: `video`, `audio`, and `audio_transcript`. In practice
this fused **three distinct user intents** into one destructive action:

1. *Get a transcript*: the user wants the **text** of a talk; audio is only a
   means to that end.
2. *Save the video offline*: keep a playable local copy.
3. *Convert a long video to an audio-only "podcast"*: deliberately drop the
   video.

Because the only transcript path was `audio_transcript`, asking for a transcript
**downloaded the audio and flipped `memo.type` from `video` to `audio`**
(`ingest.localize_memo_task`: `memo.type = result["type"]`). The inline video
embed is gated on `type === 'video' && !file_path`, so the flip silently
**destroyed the video**: the user lost their video to get its text. A transcript
is a *property* of a memo, not a memo type; coupling the two was the root error.

### Decision

**Transcript extraction is a separate, non-destructive capability that never
changes a memo's `type` or `file_path`.** It is independent of "Make it local"
(file capture). Two orthogonal axes:

- **Transcript** (`POST /memos/:id/transcribe` → `core/transcript.py`): produce
  text only. The memo keeps its type and its remote embed.
- **Make it local** (`POST /memos/:id/localize` → `core/localize_media.py`):
  capture a local file. `mode='audio'` remains an **explicit** video→audio
  podcast conversion (the third intent above), now clearly labeled and warned in
  the UI, never a transcript side door. The `audio_transcript` mode is removed.

#### Transcript pipeline: caption-first, STT fallback

`core/transcript.py` `get_transcript(url)`:

1. **Captions:** `yt-dlp --skip-download --write-subs --write-auto-subs
   --sub-format vtt` pulls the source's own subtitles **without downloading the
   media**. Fast, free, no Whisper. The VTT is parsed (inline word-timing tags
   stripped, rolling auto-caption duplicates de-overlapped) into text with inline
   `[mm:ss]` markers.
2. **STT fallback:** if the host exposes no captions, download the audio to a
   **temp** directory, run faster-whisper (now emitting per-segment `[mm:ss]`
   markers), then **delete the temp file**. The memo's `type`/`file_path` are
   untouched: a video memo stays a video memo.

The result is stored in `content_text` (so it embeds for RAG + is searchable),
with `transcript_source` recording `captions` vs `stt` for a UI badge. Both a
local file and a remote-only memo run the same `transcript_memo_task` — see the
2026-08-07 update below, which merged what were originally two paths.

#### On-demand, multi-mode summary

Summaries are generated lazily per mode, each a single Ollama call fed the
**full** transcript/content (`core/rag.py` `SUMMARY_MODES`):

- **`timestamp`:** chronological bullet outline anchored to the inline `[mm:ss]`
  markers (only offered for video/audio, since it depends on those markers).
- **`insights`:** key takeaways as bullets (mirrored to `ai_summary` for
  back-compat).
- **`essay`:** flowing prose.

Results cache per-mode in the `summaries` JSON column so switching back is
instant. Inline timestamps live **in the transcript text itself** (no separate
segments table), which is what makes the timestamp mode possible without extra
storage.

#### Scope: the whole video type (ADR-001)

Both caption pull and STT run through yt-dlp, which abstracts every video host,
so this lights up for YouTube, Vimeo, Dailymotion, TikTok, etc. simultaneously.
`canTranscript(memo)` in `lib/media.ts` is the single predicate. Hosts with no
captions fall back to STT; hosts with neither (auth-walled/private) degrade to an
error state with "open original" still available, never a dead end.

### Alternatives considered

| Option | Why rejected |
|--------|--------------|
| **Keep `audio_transcript` (download audio + flip type)** | The root bug: destroys the video to get its text and conflates three intents. |
| **Always Whisper STT, ignore host captions** | Slower and heavier for the common case; YouTube/Vimeo already publish accurate captions for free. STT is the fallback, not the default. |
| **Separate `transcript_segments` JSON column for timestamps** | More storage + a migration for data that rides for free as inline `[mm:ss]` in the text the model already reads. I made the transcript-first call instead. |
| **A second inline "audio tab" alongside the video** | Treats the symptom. The real fix is to stop the type flip so the video never disappears in the first place; the existing Description/Transcript tabs then suffice. |

### Consequences

- A video memo can gain a transcript **and** keep its inline player: the
  reported bug is structurally impossible now (transcript never sets
  `type`/`file_path`).
- New columns: `transcript_source`, `summaries` (migration
  `backend/migrate_transcript_summary.py`, PRAGMA-guarded ALTER TABLE).
- "Make it local → Audio only" is now an explicit, warned podcast conversion:
  the long-video→podcast workflow is preserved, just no longer the transcript
  path.
- Summary is now three modes instead of one; the single `ai_summary` is kept in
  sync for the `insights` mode so nothing downstream breaks.
- Memos already flipped to `audio` by the old `audio_transcript` path are not
  auto-migrated; they can be re-saved or repaired manually.

### Update (2026-08-07): "done" must mean there is a transcript

An Instagram reel showed its **post caption** under "Transcript". Three things
had to be true at once, and all three were:

1. **Whisper's VAD gate can silence a whole clip.** `vad_filter=True` scores sung
   vocals, whispered delivery and speech buried in a mix as non-speech. On the
   reported clip it dropped *every* segment — 0 lines out. Decoding the same file
   ungated returns the lyrics in full. `_transcribe_sync` now runs a second,
   ungated pass whenever the first comes back empty; the gate stays the default
   because it is right for talking-head audio.
2. **An empty run was still marked `done`.** `transcribe_memo_task` only wrote
   `error` on an exception, so "no text" landed as a success with `content_text`
   untouched.
3. **`content_text` is seeded with the source's description at ingest.** So the
   UI's "status is done + content_text exists ⇒ show it as the transcript" read
   an Instagram blurb as speech.

The invariant now: **`transcript_status == 'done'` means `content_text` really is
a transcript of the audio.** Nothing produces text ⇒ `error`, retryable. One
predicate, `classify.has_transcript(memo)`, additionally rejects text that is
verbatim the memo's own `video_description`/`description`; the API ships it as
`has_transcript` and the frontend reads it through `media.ts` `transcriptText()`,
so no render site re-derives the rule (ADR-001). Summary source and Ask context
go through the same predicate. A startup pass clears the status on memos already
sitting in the bad state, so they offer "Get transcript" again.

The split path is also gone. `transcribe_memo_task` (local file ⇒ Whisper only)
and `transcript_memo_task` (remote ⇒ captions, then Whisper) are one pipeline:
`get_transcript(url, local_path=…)` tries host captions whenever there is a
`source_url` — a downloaded video gets its free CC too — then Whispers the local
file if there is one (no second download) or a temp audio pull if there isn't.
The old name remains as a delegating wrapper so jobs queued as `kind='transcribe'`
by an older build still run.

---

## ADR-003: "Make it local" visibility is gated to remote, localizable media (tiered capture)

**Date:** 2026-06-02 · **Status:** Shipped

### Context

A saved URL can be captured in several different ways depending on what it is.
The "Make it local" panel (which downloads a remote media item to a local file
via yt-dlp) was appearing on memo types where it is meaningless (articles,
links, images, notes, documents), cluttering the detail page and confusing
users. "Make it local" is only meaningful for a remote, yt-dlp-pullable media
item that is not already stored as a local file.

At the same time, different memo types require different capture strategies at
save time. Lumping all URLs under a single action model obscures these
differences and creates implicit dead ends for non-media types.

### Decision

OpenMemo uses a **tiered capture strategy** keyed off memo type. "Make it
local" is exactly **one tier**, not a universal action available everywhere:

| Memo type | Capture strategy | Make it local? |
|-----------|-----------------|----------------|
| `link` / `article` | Server-side scrape (headless Chromium, see ADR-002): content + hero image captured at save time | No |
| `image` (including social photo pages such as FB/IG/X) | Scrape the real image URL; store locally at ingest | No |
| `video` / `audio` from a yt-dlp platform (remote, not yet downloaded) | Platform iframe/embed available immediately; **"Make it local"** appears to download a playable local copy | **Yes** |
| Auth-walled private media | Browser extension (logged-in session); no logged-out download path | No |

The decision of whether to show the panel is centralized in a single predicate
`canMakeLocal(memo)` in `frontend/src/lib/media.ts`:

- `memo.type` is `'video'` or `'audio'`
- `memo.source_url` is present (remote origin exists)
- `memo.file_path` is absent (not already downloaded)
- `memo.localize_status !== 'done'` (job not already completed)

The panel renders in `MemoDetail`, below the platform embed.  All four
conditions must hold; failing any one suppresses the panel.

See `docs/make-it-local.md` for the full implementation, gating predicate,
component placement, download modes, and end-to-end user flow.

### Alternatives considered

| Option | Why rejected |
|--------|--------------|
| **Show "Make it local" on every memo type** | Meaningless and misleading on non-media types: implies you can "download" an article or a note. Adds clutter without value. |
| **Scatter per-type `if` conditionals across components** | They drift out of sync as the codebase grows; violates the single-source principle established in ADR-001 (memo-type changes must be systematic across the whole type, not scattered per-provider). |
| **Separate "download" button per type with no shared predicate** | Same fragmentation risk; harder to test; requires updating multiple render sites when the localize eligibility rules change. |

### Consequences

- One predicate (`canMakeLocal`) is the single source of truth for panel
  visibility; updating it propagates correctly to every render site with no
  drift.
- Non-qualifying memo types fall back to their type-appropriate action (Open
  original, image preview, editable note, Download original). No memo type is
  a dead end.  Satisfies the graceful-fallback rule from ADR-001.
- The tiered model makes the capture strategy for each memo type explicit and
  auditable in one place (this ADR + the predicate), rather than implicit in
  scattered component logic.
- New yt-dlp-supported types (e.g. a future `podcast` type) are opted in by
  updating `canMakeLocal` alone; everything else is unchanged.

---

## ADR-002: Self-hosted headless Chromium replaces Microlink for link extraction

**Date:** 2026-06-02 · **Status:** Shipped

### Context

OpenMemo saves any URL as a link memo by fetching the page and extracting its
title, description, thumbnail (via `og:image`), and readable content. Two
categories of page resist a plain HTTP fetch:

1. **Antibot / JS-challenge pages:** sites protected by Cloudflare's *managed
   challenge* return HTTP 202 with a tiny JavaScript stub. The stub has no
   OpenGraph data; the real DOM only appears after the challenge JS runs in a
   real browser. Examples: Dribbble, Behance.

2. **JS-rendered SPAs:** pages whose `<head>` metadata is injected by
   client-side JavaScript after the initial HTML loads, leaving a plain fetch
   with nothing useful.

The previous code path used the **Microlink API** (free tier) as the fallback
for these cases. Two problems broke that:

- `extract_url` was refactored to call `raise_for_status()`, which lets
  HTTP 202 challenge stubs pass as successful; the Microlink call never
  triggered.
- Even when reached, Microlink's free tier began returning `EPROXYNEEDED` for
  any site that uses antibot protection, with a prompt to upgrade to the paid
  PRO plan. The sites Microlink now refuses are exactly the antibot-protected
  ones I needed it for.

OpenMemo is **local-first** and must not depend on a paid third-party API.

### Decision

Embed a self-hosted **headless Chromium** (via Playwright) directly in the
`openmemo-api` Docker image. When a plain HTTP fetch is not enough, the app
drives a real browser that executes challenge JS and delivers the fully rendered
DOM (including real `og:image` and readable content) with no third-party API,
no key, and no per-site rate limit.

Microlink was **removed entirely** from the codebase (no fallback, no free
tier).

#### How it works

`backend/core/extractor.py` `extract_url()` implements a three-stage chain:

1. **Fast plain HTTP fetch** (`httpx`). If the response is a genuine HTTP 200
   *and* `_parse_html()` produces usable content (title / image / text), return
   immediately. A non-200 response (including a 202 challenge stub) or a 200
   that renders to nothing falls through to the next stage.

2. **Headless render** (`_minimal_link()` → `render_page()` in
   `backend/core/headless.py`). Launches Chromium, navigates to the URL,
   waits for `og:image` / `og:title` meta to appear (up to 12 s), then for
   network idle (up to 6 s), then reads `page.content()`. The rendered HTML is
   fed back to `_parse_html()`. This stage executes the Cloudflare challenge JS
   so the real DOM is available.

3. **Direct OpenGraph scrape** (`_fetch_og_meta()`). A lightweight browser-UA
   `httpx` request that reads only meta tags, for pages that block the API
   path but serve HTML fine to a real user-agent. This is a cheaper fallback
   before the final safety net.

4. **Preview-unavailable card** (final fallback). A memo is still created with
   the source URL intact so the user can open the original: a save never
   dead-ends.

`backend/core/headless.py` is a **lazy singleton**: Chromium launches on first
use, stays warm across requests (each render gets its own incognito
`BrowserContext`, closed after the request), and is shut down cleanly via
`close_browser()` called from the FastAPI app lifespan in `backend/main.py`.
If Playwright or the binary is unavailable, `render_page()` returns `None` and
the chain degrades to the plain-fetch path: the feature is purely additive.

The browser binary is installed in the Docker image via:

```dockerfile
RUN python -m playwright install --with-deps chromium chromium-headless-shell
```

`playwright>=1.49.0` is declared in `backend/requirements.txt`; the OS
libraries are pulled by `--with-deps` on the slim Debian base.

#### Scope boundary

This solves **antibot** (Cloudflare managed challenge) for **public** pages.
It does **not** defeat **auth walls**: private Facebook photos, logged-in
Instagram posts, and similar content require a valid session cookie that no
anonymous browser can supply. Those links still need the browser extension.
Antibot solved ≠ auth-wall solved.

### Alternatives considered

| Option | Why rejected |
|--------|--------------|
| **Microlink PRO** (paid API) | Violates local-first principle; OpenMemo must work without any cloud API or subscription. |
| **`curl_cffi` TLS impersonation** | Tested: the managed JS challenge is not a TLS fingerprint problem; both `curl_cffi` and `cloudscraper` still receive HTTP 202. A real JavaScript engine is required. |
| **`browserless` sidecar container** | The underlying engine Microlink uses; cleaner isolation, but adds ~1 GB extra container and more infrastructure orchestration. Embedding Chromium in the API image is simpler and sufficient for a single-user local app. |
| **Ignore antibot sites / extension-only** | Leaves Dribbble, Behance, and similar sites permanently broken as link memos. I rejected it; these are legitimate design-inspiration sources. |

### Consequences

- **Image size:** `openmemo-api` grows by approximately 400 MB (Chromium
  binary + required OS libraries installed via `--with-deps`).
- **Ingest latency:** saving a bot-walled link now takes roughly 10 s while
  the headless render completes. The render runs in-request synchronously; a
  possible future improvement is to move it to the existing background ingest
  task.
- **Container flags:** Chromium runs with `--no-sandbox` and
  `--disable-dev-shm-usage` inside the Docker container, as required when
  there is no user-namespace sandbox. This is standard and expected for
  containerized headless browsers.
- **No third-party dependency for link scraping:** the entire extraction chain
  (`extract_url` → `_minimal_link` → `render_page` → `_parse_html`) runs
  locally. A save works fully offline (except for the actual page fetch).

---

## ADR-001: Memo-type changes are systematic across the whole type, not per-provider

**Date:** 2026-06-02 · **Status:** Shipped

### Context

Every memo has a *type* (`video`, `audio`, `link`, `image`, `document`, …), and
each type spans many *providers* / hosts:

- **video:** YouTube, Vimeo, Instagram, TikTok, Facebook, X, VK, Dailymotion,
  Twitch, Streamable, …
- **audio:** SoundCloud, Bandcamp, Mixcloud, …

Repeatedly, a feature was built for one provider and hardcoded to it, silently
breaking every other provider of the same type:

- The detail-page video embed handled **only YouTube**. Vimeo, Instagram,
  TikTok, VK and every other host got no inline player and a dead
  "No preview available" in the lightbox.
- The minimal video card showed a brand glyph only for YouTube/Vimeo; every
  other host fell back to a generic "video file" icon.

A user who never touches YouTube (say someone who only saves VK or Vimeo video)
experiences the feature as broken, even though "it works" for the provider it
was built against. A "YouTube embed" task is really a **video-type** task; an
"audio player" task is really an **audio-type** task.

### Decision

When a feature or change touches one provider/variant of a memo type, the
**default scope is the entire memo type** (every provider of that type), not
the single provider that prompted the work. Provider differences are routed
through a **shared abstraction**, never inlined as per-host conditionals
scattered across render components.

Operating rules:

1. **Default scope = the memo type.** "Add a video embed" means *all* video
   hosts. "Restyle the audio player" means *all* audio sources: change it for
   SoundCloud, change it for Bandcamp and Mixcloud too.
2. **Centralize provider differences.** One registry/abstraction
   (e.g. `frontend/src/lib/platforms.ts` for video hosts) consumed by every
   render site: card, lightbox, detail. No `if (host === 'youtube')` sprinkled
   through components.
3. **Confirm scope before starting.** If a request names a single provider,
   **stop and confirm with the user before coding**: surface a short plan and
   ask: *"this touches the `<type>` memo type; apply to all `<type>` providers,
   or just `<provider>`?"* Do not begin until the user confirms. Keep the user
   in the loop on scope.
4. **Graceful fallback is mandatory.** A provider I did not explicitly wire
   must still degrade safely (Open original / Make it local), never a dead end.
   This guarantees robustness for hosts I haven't special-cased (e.g. VK).

### Consequences

- Slightly more upfront thought per change, in exchange for no silent
  regressions for non-default providers.
- Provider logic lives in one place and is unit-testable as a matrix
  (see `frontend/src/lib/platforms.test.ts`).
- A new provider is added in one file and lights up card + lightbox + detail
  simultaneously.

### Examples

- ❌ YouTube-only embed in `MemoDetail` → VK / Vimeo / Instagram users get nothing.
- ✅ Registry-driven embed across all video hosts + graceful Open original.
- ❌ SoundCloud-only audio-player restyle → Bandcamp / Mixcloud drift out of sync.
- ✅ One audio-player treatment applied to every audio source.

### Reference implementation

The video embed work (changelog 2.0.3) is the canonical example: a single
`lib/platforms.ts` registry maps host → brand glyph + embed URL, consumed by
`MemoCard`, `Lightbox`, and `MemoDetail`, with graceful fallback for unknown
hosts and a host test matrix in `lib/platforms.test.ts`.
