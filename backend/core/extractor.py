"""Content extractors for URLs, PDFs, documents, images."""
import asyncio
import logging
import re
import json
import base64
from pathlib import Path
from urllib.parse import urlparse, urljoin, unquote

import httpx
from bs4 import BeautifulSoup
import html2text

from backend.core.ollama_client import ollama_client

log = logging.getLogger(__name__)


# --- Defuddle-style metadata extraction (ported from Obsidian Clipper) ---

# Elements that are never part of the main content.
_JUNK_TAGS = [
    "script", "style", "noscript", "iframe", "svg", "form", "button",
    "nav", "footer", "aside", "header",
]
_JUNK_SELECTORS = [
    '[role="navigation"]', '[role="banner"]', '[role="contentinfo"]',
    '[aria-hidden="true"]', ".nav", ".navbar", ".menu", ".sidebar",
    ".footer", ".header", ".comments", ".comment", ".share", ".social",
    ".related", ".newsletter", ".cookie", ".ad", ".ads", ".advert",
    ".promo", ".popup", ".modal",
]


def _meta(soup: BeautifulSoup, key: str, val: str) -> str:
    """First matching <meta> content by name OR property, case-insensitive.

    `key` is kept for call-site readability; lookup checks both attributes
    like Defuddle's getMetaContent.
    """
    pat = re.compile(f"^{re.escape(val)}$", re.I)
    for attr in ("property", "name"):
        tag = soup.find("meta", attrs={attr: pat})
        if tag and tag.get("content"):
            return tag["content"].strip()
    return ""


def _extract_jsonld(soup: BeautifulSoup) -> list[dict]:
    """All schema.org JSON-LD objects on the page (flattened)."""
    out: list[dict] = []

    def _walk(obj):
        if isinstance(obj, dict):
            out.append(obj)
            for v in obj.values():
                _walk(v)
        elif isinstance(obj, list):
            for v in obj:
                _walk(v)

    for tag in soup.find_all("script", type="application/ld+json"):
        raw = tag.string or tag.get_text() or ""
        try:
            _walk(json.loads(raw))
        except Exception:
            continue
    return out


def _schema_image(jsonld: list[dict]) -> str:
    """schema.org image: string | {url} | [..] — first usable URL."""
    for obj in jsonld:
        img = obj.get("image") or obj.get("thumbnailUrl")
        if not img:
            continue
        if isinstance(img, str):
            return img
        if isinstance(img, dict) and img.get("url"):
            return img["url"]
        if isinstance(img, list) and img:
            first = img[0]
            if isinstance(first, str):
                return first
            if isinstance(first, dict) and first.get("url"):
                return first["url"]
    return ""


def _preload_image(soup: BeautifulSoup) -> str:
    """The hero image a page PRELOADS, for pages that publish no og:image.

    A storefront or SPA renders its product shot client-side, so the server
    HTML carries no og:image and no `<img>` worth scoring - but it does carry
    `<link rel="preload" as="image" fetchpriority="high" href="...">` for the
    very photo the page is about, because preloading the LCP image is how a
    page wins Core Web Vitals. That link is in the plain-fetch HTML, needs no
    browser, and points at a CDN that serves it without a challenge.

    Temu is the case that found this: og:title, og:description and og:type are
    all set, og:image never is, so every saved product came back as a bare
    card. The rule is host-agnostic on purpose (ADR-001) - any page that
    preloads its hero hands us the same thing.

    Prefers fetchpriority="high", then the widest variant when the CDN encodes
    a width in the URL, so `.../x.jpeg?imageView2/2/w/1300` beats the `w/500`
    thumbnail sitting next to it.
    """
    hi: list[str] = []
    rest: list[str] = []
    for link in soup.find_all("link"):
        rel = link.get("rel") or []
        # `rel` is a multi-valued attribute, so bs4 hands back a list.
        rels = [rel] if isinstance(rel, str) else list(rel)
        if not any(r.lower() == "preload" for r in rels):
            continue
        # HTML parsers lowercase attribute names: fetchPriority -> fetchpriority.
        if (link.get("as") or "").lower() != "image":
            continue
        href = (link.get("href") or "").strip()
        if not href or href.startswith("data:"):
            continue
        (hi if (link.get("fetchpriority") or "").lower() == "high" else rest).append(href)

    for group in (hi, rest):
        if group:
            return max(group, key=_url_width_hint)
    return ""


# A width encoded in an image URL, only in the shapes that unambiguously mean
# "width": `/w/1300`, `?width=1300`, `&w=1300`, and the `_1300x` prefix of a
# `_1300x1300` pair. Deliberately narrow - matching any number after a slash
# would read an id out of `/product/12345/x.jpg` as a width.
_WIDTH_IN_URL = re.compile(r"(?:\bw(?:idth)?[/=](\d{2,5})|_(\d{2,5})x\d)", re.I)


def _url_width_hint(url: str) -> int:
    """Largest number that unambiguously reads as a pixel width in `url`, else 0.

    Used only to rank several preloaded variants of the SAME picture against
    each other, so a wrong answer costs a smaller thumbnail, never a wrong
    image."""
    best = 0
    for m in _WIDTH_IN_URL.finditer(url):
        raw = m.group(1) or m.group(2)
        try:
            n = int(raw)
        except (TypeError, ValueError):
            continue
        if 16 <= n <= 8192:
            best = max(best, n)
    return best


def _pick_image(soup: BeautifulSoup, jsonld: list[dict], base_url: str) -> str:
    """Image priority: og:image → twitter:image → schema → link → preloaded hero → largest <img>."""
    candidates = [
        _meta(soup, "property", "og:image"),
        _meta(soup, "property", "og:image:url"),
        _meta(soup, "name", "twitter:image"),
        _meta(soup, "name", "twitter:image:src"),
        _schema_image(jsonld),
        _meta(soup, "name", "sailthru.image.full"),
    ]
    link_img = soup.find("link", rel=re.compile(r"image_src", re.I))
    if link_img and link_img.get("href"):
        candidates.append(link_img["href"])
    # Before the hero-<img> guess: a preloaded LCP image is the page telling us
    # which picture it is about, where scoring rendered <img> tags cannot.
    candidates.append(_preload_image(soup))

    for c in candidates:
        if c and c.strip():
            return urljoin(base_url, c.strip())

    # Last resort: largest content <img> (skip icons/spacers/data URIs).
    root = soup.find("article") or soup.find("main") or soup.body or soup
    best = ""
    best_area = 0
    for img in root.find_all("img"):
        src = img.get("src") or img.get("data-src") or ""
        if not src or src.startswith("data:"):
            continue
        try:
            area = int(img.get("width", 0)) * int(img.get("height", 0))
        except (TypeError, ValueError):
            area = 0
        if area >= best_area:
            best_area = area
            best = src
    if best:
        return urljoin(base_url, best)
    return ""


def _clean_content_node(soup: BeautifulSoup):
    """Find the main content root and strip junk in-place. Returns the node."""
    root = (
        soup.find("article")
        or soup.find("main")
        or soup.find(attrs={"role": "main"})
        or soup.body
        or soup
    )
    for tag in root.find_all(_JUNK_TAGS):
        tag.decompose()
    for sel in _JUNK_SELECTORS:
        for el in root.select(sel):
            el.decompose()
    return root


def _parse_html(html: str, base_url: str, url: str, domain: str) -> dict | None:
    """Parse fetched/rendered HTML into a memo dict (Defuddle-style: OpenGraph +
    JSON-LD + readable content -> Markdown). Returns None when the page yields
    nothing usable (no title, image, or content) so the caller can escalate."""
    soup = BeautifulSoup(html, "lxml")
    jsonld = _extract_jsonld(soup)

    title = (
        _meta(soup, "property", "og:title")
        or next((o["headline"] for o in jsonld if isinstance(o.get("headline"), str)), "")
        or (soup.title.string.strip() if soup.title and soup.title.string else "")
    )
    description = (
        _meta(soup, "name", "description")
        or _meta(soup, "property", "og:description")
        or _meta(soup, "name", "twitter:description")
        or next((o["description"] for o in jsonld if isinstance(o.get("description"), str)), "")
    )
    thumbnail = _pick_image(soup, jsonld, base_url)
    # The site icon is no longer stored on the row. It is derived from
    # source_domain at serve time from a file we hold, one per domain,
    # see backend/core/favicons.py. Storing Google's URL meant the
    # dashboard fetched an icon from Google per card, forever.
    favicon = None
    root = _clean_content_node(soup)
    for img in root.find_all("img"):
        src = img.get("src") or img.get("data-src")
        if src and not src.startswith("data:"):
            img["src"] = urljoin(base_url, src)
        elif not src:
            img.decompose()
    for a in root.find_all("a", href=True):
        a["href"] = urljoin(base_url, a["href"])

    h = html2text.HTML2Text()
    h.ignore_links = False
    h.ignore_images = False
    h.body_width = 0
    content_text = h.handle(str(root))
    content_text = re.sub(r"\n{3,}", "\n\n", content_text).strip()

    # Nothing usable -> let the caller try the headless path or a minimal card.
    if not title.strip() and not thumbnail and not content_text.strip():
        return None

    return {
        "title": title.strip(),
        "description": description.strip(),
        "content_text": content_text,
        # Markdown (not raw HTML) -- MemoDetail renders this via ReactMarkdown.
        "content_raw": content_text,
        "source_url": url,
        "source_domain": domain,
        "source_favicon": favicon,
        "thumbnail_path": thumbnail,
        # Saved web pages are filed as "link" (a webpage IS a link).
        "type": "link",
    }


# Content-types that map to a non-media memo type (image/audio/video are handled
# by their MIME prefix). Extends the extension-based path for extensionless URLs.
_CTYPE_CAT = {"application/pdf": "document"}


def _direct_media_memo(url: str, domain: str, ctype: str | None = None) -> dict | None:
    """Build a memo dict for a URL that points straight at a file, else None.

    A direct file link (https://site/photo.jpg, /track.mp3, /paper.pdf) is NOT a
    web page; scraping it as HTML yields a blank card (no OG tags, no readable
    body). Detect it by path extension first (no network), then by an
    already-fetched Content-Type (covers extensionless URLs). An image renders
    immediately via thumbnail_path (the remote URL, cached locally afterwards);
    audio/video/document keep source_url so the card files correctly and
    auto-download / "Make it local" can pull a playable copy (ADR-003/005)."""
    from backend.core.security.upload import categorize_extension

    path = urlparse(url).path
    cat: str | None = None
    ext = Path(path).suffix.lower()
    if ext:
        c = categorize_extension(ext)
        if c in ("image", "video", "audio", "document"):
            cat = c
    if cat is None and ctype:
        ct = ctype.split(";")[0].strip().lower()
        if ct in _CTYPE_CAT:
            cat = _CTYPE_CAT[ct]
        elif ct.startswith(("image/", "audio/", "video/")):
            cat = ct.split("/", 1)[0]
    if cat is None:
        return None

    name = unquote(Path(path).name) or domain
    return {
        "title": name,
        "description": "",
        "content_text": "",
        "source_url": url,
        "source_domain": domain,
        "source_favicon": None,
        "thumbnail_path": url if cat == "image" else "",
        "type": cat,
    }


# Cloudflare challenge page titles / body markers that indicate the plain-HTTP
# response is an interstitial, not real content. When detected we escalate to
# the headless browser path instead of returning the challenge page as a memo.
_CF_TITLE_MARKERS = {
    "human verification",
    "just a moment",
    "attention required",
    "checking your browser",
    "please wait",
    "security check",
    "ddos protection",
    "one more step",
}
_CF_BODY_MARKERS = [
    "__cf_chl_opt",
    "cf-browser-verification",
    "cdn-cgi/challenge-platform",
    "cf-challenge-running",
    "cf-wrapper",
    "jschl-answer",
]


def _looks_like_bot_wall(raw_html: str) -> bool:
    """Interactive human-verification wall in a plain-fetch response.

    Reuses the headless detector so the plain and rendered paths agree on what
    a wall is. Returning True routes the URL to `_minimal_link`, which tries a
    real browser once and then files the honest link card."""
    try:
        from backend.core.headless import _looks_like_bot_wall as _wall

        return _wall(raw_html)
    except Exception:
        return False


def _looks_like_consent_gate(text: str) -> bool:
    """Cookie-consent gate in extracted text. Shares the headless detector so
    the rendered and plain paths agree on what a gate is."""
    try:
        from backend.core.headless import _looks_like_consent_wall

        return _looks_like_consent_wall(text)
    except Exception:
        return False


def _is_cf_challenge(parsed: dict | None, raw_html: str) -> bool:
    """Return True if the parsed result or raw HTML looks like a CF challenge."""
    if parsed is not None:
        title_lower = (parsed.get("title") or "").lower().strip()
        if title_lower in _CF_TITLE_MARKERS:
            return True
    return any(m in raw_html for m in _CF_BODY_MARKERS)


async def extract_url(url: str) -> dict:
    """Extract content from a URL (article, page).

    Plain HTTP fetch first (fast, covers most sites). If the response is a
    bot-challenge stub (non-200, e.g. Cloudflare 202), a 200 that renders to
    nothing (JS SPA / antibot wall), or a 200 that is a Cloudflare challenge
    interstitial (title "Human Verification" etc.), escalate to `_minimal_link`
    which drives a real headless browser past the challenge."""
    parsed_url = urlparse(url)
    domain = parsed_url.netloc.lstrip("www.")

    # Direct file link (…/photo.jpg, …/track.mp3, …/paper.pdf) — not a web page.
    # File it from the extension so it renders/files correctly instead of
    # scraping to a blank card. No network needed.
    direct = _direct_media_memo(url, domain)
    if direct is not None:
        return direct

    async with httpx.AsyncClient(
        timeout=30.0,
        follow_redirects=True,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.5",
        },
    ) as client:
        try:
            resp = await client.get(url)
            resp.raise_for_status()
            # Extensionless direct media (a CDN URL with no suffix) — catch it
            # from the Content-Type now that the response is in hand.
            direct = _direct_media_memo(url, domain, resp.headers.get("content-type"))
            if direct is not None:
                return direct
            # Only a real 200 carries real content; a 2xx-but-not-200 is a
            # challenge interstitial (Cloudflare managed challenge -> HTTP 202 +
            # JS stub). Route anything non-200, or a 200 that renders to nothing
            # OR to a CF challenge page, to the headless path.
            if resp.status_code == 200:
                parsed = _parse_html(resp.text, str(resp.url), url, domain)
                if (
                    parsed is not None
                    and not _is_cf_challenge(parsed, resp.text)
                    and not _looks_like_bot_wall(resp.text)
                ):
                    return parsed
        except Exception:
            pass

    return await _minimal_link(url, domain)


async def extract_pdf(file_path: str) -> dict:
    """Extract text from PDF."""
    import asyncio
    from pypdf import PdfReader
    
    def _read_pdf():
        reader = PdfReader(file_path)
        pages_text = []
        for page in reader.pages:
            text = page.extract_text()
            if text:
                pages_text.append(text)
        return "\n\n".join(pages_text)
    
    content = await asyncio.to_thread(_read_pdf)
    filename = Path(file_path).stem
    
    return {
        "title": filename,
        "description": content[:200] if content else "",
        "content_text": content,
        "type": "document",
    }


async def extract_docx(file_path: str) -> dict:
    """Extract text from DOCX."""
    import asyncio
    from docx import Document
    
    def _read_docx():
        doc = Document(file_path)
        paragraphs = [p.text for p in doc.paragraphs if p.text.strip()]
        return "\n\n".join(paragraphs)
    
    content = await asyncio.to_thread(_read_docx)
    filename = Path(file_path).stem
    
    return {
        "title": filename,
        "description": content[:200] if content else "",
        "content_text": content,
        "type": "document",
    }


async def extract_image(file_path: str) -> dict:
    """Extract description from image using vision model."""
    import asyncio
    
    def _read_image():
        with open(file_path, "rb") as f:
            return base64.b64encode(f.read()).decode("utf-8")
    
    image_data = await asyncio.to_thread(_read_image)
    
    # Use vision model to describe
    try:
        caption = await ollama_client.vision(image_data)
    except Exception:
        caption = ""
    
    filename = Path(file_path).stem
    
    return {
        "title": filename,
        "description": caption[:200] if caption else "",
        "content_text": caption,
        "type": "image",
    }


# Domains where yt-dlp should be tried first before article scraping.
# yt-dlp supports 1000+ sites; this list just gates the fast path so we
# don't run yt-dlp on every article URL. Add domains here as needed.
_VIDEO_DOMAINS = (
    "youtube.com", "youtu.be",
    "vimeo.com",
    "dailymotion.com",
    "twitch.tv",
    "facebook.com", "fb.com", "fb.watch",
    "instagram.com",
    "tiktok.com",
    "twitter.com", "x.com",
    "threads.net", "threads.com",
    "reddit.com",
    "rumble.com",
    "odysee.com",
    "bitchute.com",
    "bilibili.com",
    "nicovideo.jp",
    "streamable.com",
    "streamja.com",
    "clips.twitch.tv",
    "medal.tv",
    "mixcloud.com",
    "soundcloud.com",
    "bandcamp.com",
    "pornhub.com",
)

# Audio-only hosts. These also live in _VIDEO_DOMAINS (yt-dlp pulls them like any
# site), but the item is AUDIO, not video. Centralized so classification +
# fallback never mistype them — a transient yt-dlp probe failure must not turn a
# SoundCloud track into a dead "video" memo (ADR-005, ADR-001). One source of
# truth, consumed by extract_video's fallback and classify.derive_memo_type.
_AUDIO_DOMAINS = (
    "soundcloud.com",
    "bandcamp.com",
    "mixcloud.com",
    "audius.co",
    "audiomack.com",
)


def is_audio_host(url: str) -> bool:
    """True when the URL is from a known audio-only platform (SoundCloud, etc.)."""
    try:
        domain = urlparse(url).netloc.lower()
    except Exception:
        return False
    return any(d in domain for d in _AUDIO_DOMAINS)


def detect_url_type(url: str) -> str:
    """Return 'video' if the URL is from a known video/media platform, else 'article'."""
    domain = urlparse(url).netloc.lower()
    if any(d in domain for d in _VIDEO_DOMAINS):
        return "video"
    return "article"


# Video hosts that have a reliable inline iframe player on the frontend (mirrors
# lib/platforms.ts). A video from one of these plays remotely in the embed, so we
# do NOT auto-download it (saves disk on big platforms like YouTube). A video
# WITHOUT an embed — Threads, Reddit, an unknown host — has no remote player, so
# it is auto-localized on save (sniff/yt-dlp) to become playable and survive the
# source being deleted. Single source of truth for the "should we auto-localize a
# video?" decision (ADR-001 — no per-host code at the call sites).
_EMBED_VIDEO_HOSTS = (
    "youtube.com", "youtu.be", "youtube-nocookie.com",
    "vimeo.com",
    "instagram.com",
    "tiktok.com",
    "twitter.com", "x.com",
    # Facebook is deliberately NOT here. Its embed does not play a share link:
    # fetching the player openMemo would use for facebook.com/share/r/… returns
    # a page with no video element and a login prompt, so a memo saved from one
    # held a thumbnail and nothing playable. yt-dlp reads the same link fine —
    # eight formats, up to 1920p, measured 2026-09-09 — it was simply never
    # asked, because this list said the host would take care of it.
    #
    # A Facebook video is now downloaded like any host with no dependable
    # player. Clips are small: five already in one library have a median of
    # 3.6 MB. A long Facebook video will download in full, which is the known
    # cost of this line and the reason a size-aware rule was attempted and
    # parked (docs/parked-2026-09-09-download-policy.md).
    "dailymotion.com", "dai.ly",
    "streamable.com",
    "twitch.tv",
)


def has_embed_player(url: str) -> bool:
    """True when the URL's host has a reliable inline iframe player (YouTube,
    Vimeo, …). Mirrors the frontend platform registry. A video without an embed
    (Threads, Reddit, unknown host) is auto-localized on save instead."""
    try:
        host = urlparse(url).netloc.lower()
    except Exception:
        return False
    return any(h in host for h in _EMBED_VIDEO_HOSTS)


# Paths that unambiguously mean "still photo" on an otherwise video-capable host.
# Lets a photo post (FB photo, TikTok photo mode, X/Twitter photo) be filed as an
# image instead of a video. Deliberately conservative — ambiguous paths (e.g.
# Instagram /p/, which can be photo OR video) are left out so a real video is
# never mislabeled a photo. yt-dlp still wins whenever it can pull an actual video.
#
# Reddit's post permalink `/r/<sub>/comments/<id>/` is DELIBERATELY absent: a
# thread can be a video, a photo, or plain text, and only the scoped read can
# tell. The Reddit shapes we DO recognise here are the ones that name a still
# by themselves — a gallery post, and the /media?url= redirect (handled below
# because its evidence is in the query string, not the path).
_PHOTO_PATH_RE = re.compile(
    r"""
      facebook\.com/(?:photo\b|photo\.php|[^/]+/photos/)   # FB photo permalinks
    | tiktok\.com/@[^/]+/photo/                             # TikTok photo mode
    | (?:twitter|x)\.com/[^/]+/status/\d+/photo/           # X/Twitter photo view
    | reddit\.com/gallery/[A-Za-z0-9]+                     # Reddit gallery post
    """,
    re.I | re.X,
)

# Extensions carrying a still image, matched against a URL PATH (no query).
_IMAGE_EXT_RE = re.compile(r"\.(?:png|jpe?g|gif|webp|bmp|tiff?|avif|heic)$", re.I)


def _reddit_media_wrapper_hint(url: str) -> str | None:
    """'image' for Reddit's ``/media?url=<encoded>`` redirector when the wrapped
    URL is a still. Reddit uses this shape when a post's link goes off-site or
    to preview.redd.it; the wrapped URL is the picture, and its extension is
    the evidence. Anything not shaped like this returns None."""
    try:
        parts = urlparse(url or "")
    except Exception:
        return None
    host = (parts.netloc or "").lower()
    if host.startswith("www."):
        host = host[4:]
    if host != "reddit.com" and not host.endswith(".reddit.com"):
        return None
    if (parts.path or "") != "/media":
        return None
    from urllib.parse import parse_qs

    inner = (parse_qs(parts.query).get("url") or [""])[0]
    if not inner:
        return None
    try:
        inner_path = urlparse(unquote(inner)).path or ""
    except Exception:
        return None
    return "image" if _IMAGE_EXT_RE.search(inner_path) else None


def _url_media_hint(url: str) -> str | None:
    """Return 'image' when the URL path unambiguously points at a still photo on
    a video-capable host, else None. Centralizes photo-vs-video disambiguation so
    no classify/render site hardcodes per-host rules (ADR-001)."""
    if not url:
        return None
    if _PHOTO_PATH_RE.search(url):
        return "image"
    return _reddit_media_wrapper_hint(url)


async def extract_video(url: str) -> dict:
    """Extract metadata from any yt-dlp-supported video platform.

    Uses yt-dlp --dump-json universally — no per-site code. yt-dlp handles
    1000+ sites natively. Falls back to _minimal_link if yt-dlp fails.
    """
    import subprocess

    parsed = urlparse(url)
    domain = parsed.netloc.lstrip("www.")

    # Instagram resolves through the guest media-info API first (extractor tier
    # ladder in _instagram_resolve): yt-dlp login-walls every IG post now, and
    # only the media-info JSON carries the full carousel. Photo/carousel/video
    # all come back here; a total block returns a graceful needs-login link
    # instead of a dead video card.
    if "instagram.com" in domain:
        return await _instagram_resolve(url, domain)

    # Threads has no yt-dlp extractor, so without this the generic path below
    # fails and the fallback stamps every post `video` from the DOMAIN alone —
    # including a six-photo carousel. The resolver reads what the POST holds
    # (core/threads), scoped so a neighbouring post's clip is never the answer.
    from backend.core.permalinks import post_scope
    from backend.core.social import apply_media, classify_media
    from backend.core.threads import is_threads_url, resolve_threads

    if is_threads_url(url):
        return await resolve_threads(url, domain)

    try:
        result = subprocess.run(
            ["yt-dlp", "--dump-json", "--no-playlist",
             "--no-warnings", "--socket-timeout", "20", url],
            capture_output=True, text=True, timeout=30,
        )
        if result.returncode == 0 and result.stdout.strip():
            data = json.loads(result.stdout.strip().splitlines()[0])
            title = data.get("title") or data.get("fulltitle") or ""
            description = data.get("description") or ""
            thumbnail = (
                data.get("thumbnail")
                or ((data.get("thumbnails") or [{}])[-1]).get("url", "")
            )
            uploader = data.get("uploader") or data.get("channel") or ""
            # Prepend uploader to description so it's searchable/contextual.
            video_desc = f"{uploader}\n\n{description}".strip() if uploader else description
            # vcodec "none" + no dimensions = audio-only (SoundCloud, Bandcamp, etc.)
            is_audio = data.get("vcodec") == "none" or (
                not data.get("width") and not data.get("height")
            )
            return {
                "title": title or url,
                "description": video_desc[:500],
                "content_text": video_desc,
                "video_description": video_desc,
                "source_url": url,
                "source_domain": domain,
                "source_favicon": None,
                "thumbnail_path": thumbnail,
                "type": "audio" if is_audio else "video",
            }
    except Exception:
        pass

    # yt-dlp failed (private, login-required, unsupported, or a non-video item).
    # Instagram and Threads are handled earlier by their own resolvers and never
    # reach here. What DOES reach here is every other social permalink: a Reddit
    # text post, an X photo, a TikTok photo-mode post. All of them used to be
    # stamped `video` from the domain, because the domain is on the video list.
    #
    # So scope the render to the post and let what the post holds decide. One
    # browser pass, shared with the scrape below it (ADR "scope is the memo
    # type, not the one provider").
    # Follow a share wrapper to the post it names BEFORE rendering. A wrapper
    # matches nothing on the page it points at, so scoping from it narrows to
    # nothing and the whole feed answers instead; the resolved permalink is
    # spelled the way the page's own anchors spell it. No-op for a URL that is
    # already a permalink, or when the redirect cannot be followed.
    from backend.core.permalinks import resolve_permalink

    target = await resolve_permalink(url)
    scope = post_scope(target)
    result = await _minimal_link(
        target, domain, scope_permalink=scope["url"] if scope else None
    )
    # The memo keeps the URL the user actually saved, whatever we rendered.
    result["source_url"] = url
    post_media = result.pop("_post_media", None) or []
    post_text = result.pop("_post_text", "") or ""
    scoped = bool(result.pop("_scoped", False))

    # Say which read this was, so a narrowing that failed is visible instead of
    # being inferred from a memo that looks untouched. Only when a scope was
    # actually attempted: a URL that names no post was never going to be
    # narrowed and should not be reported as a degraded read.
    if scope:
        from backend.core.social import SCOPE_TIER_PAGE, SCOPE_TIER_POST

        result["resolve_tier"] = SCOPE_TIER_POST if scoped else SCOPE_TIER_PAGE

    # A photo post on a video host must not become a video memo. Downgrade to
    # image only when the URL path clearly says photo; an audio-only host stays
    # audio (SoundCloud/Bandcamp probe failures must not dead-end as "video" —
    # ADR-005). Otherwise the scoped post answers, and when it could not be
    # scoped the fallback is still `video` — the item may be a private or
    # region-locked video we simply could not pull, and guessing `link` there
    # would lose a real one.
    # The hint reads the PATH, so it has to read the resolved one: a share
    # wrapper's path says nothing, while the post it redirects to may say
    # `/photos/` out loud.
    result["type"] = _url_media_hint(target) or _url_media_hint(url) or (
        "audio" if is_audio_host(url)
        else classify_media(
            post_media, scoped=scoped, post_text=post_text, fallback="video"
        )
    )
    if result["type"] in ("image", "video"):
        apply_media(result, post_media)
    return result


_BROWSER_UA_HTML = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)

# Link-preview crawler UA. Meta serves full OpenGraph tags (og:image with a
# signed CDN URL, og:title/og:description with author + caption) to link-preview
# bots with NO login wall — while a browser UA gets redirected to the login
# page. Verified against a live photo post 2026-07-24 (plan:
# instagram-telegram-capture Phase 0).
_CRAWLER_UA = "facebookexternalhit/1.1 (+http://www.facebook.com/externalhit_uatext.php)"


# A leading engagement banner some networks bake into a caption, e.g.
# "417 reactions · 30 shares | Today is…". Stripped so the heading starts at the
# real first word. Requires the trailing "|" so a normal title is never touched.
_ENGAGEMENT_PREFIX = re.compile(
    r"^\s*\d[\d.,]*\s*[KMB]?\s*"
    r"(?:reactions?|likes?|views?|shares?|comments?|followers?)\b.*?\|\s*",
    re.I,
)


def concise_title(title: str, max_len: int = 100, target: int = 80) -> tuple[str, bool]:
    """Derive a heading-length title, returning (title, was_shortened).

    Some sources (Facebook, TikTok, a few YouTube/IG posts) have no title field,
    so yt-dlp / OpenGraph hand back the whole caption as the title — a memo can
    arrive with an 800-character "title". We keep the full text elsewhere (the
    memo's description / video_description) and only derive a short heading here:
    drop any engagement banner, take the first sentence, then hard-cut at a word
    boundary. Titles at or under `max_len` pass through untouched, so a normal
    title is never altered."""
    t = (title or "").strip()
    if len(t) <= max_len:
        return t, False
    # Drop a leading "417 reactions · 30 shares |" banner, keep the caption.
    t = (_ENGAGEMENT_PREFIX.sub("", t).strip() or (title or "").strip())
    # First line, then first sentence, if that already gives a clean heading.
    t = t.splitlines()[0].strip()
    m = re.match(r"(.+?[.!?])(?:\s|$)", t)
    if m and 20 <= len(m.group(1)) <= max_len:
        return m.group(1).strip(), True
    if len(t) <= max_len:
        return t, True
    # Still long → cut at the last word boundary near `target`, drop trailing
    # punctuation, add an ellipsis.
    piece = t[:target]
    sp = piece.rfind(" ")
    cut = piece[:sp] if sp > target * 0.6 else piece
    cut = re.sub(r"[\s.,;:!?|–—-]+$", "", cut)
    return cut + "…", True


def canonical_source_url(url: str) -> str:
    """Strip query + fragment from an Instagram URL so share-sheet tracking
    params (?igsh=…, ?utm_…) never make the same post look like two different
    sources. Non-Instagram URLs pass through untouched — query strings can be
    load-bearing elsewhere (e.g. youtube.com/watch?v=)."""
    try:
        parsed = urlparse(url)
        if "instagram.com" in parsed.netloc.lower():
            return parsed._replace(query="", fragment="").geturl()
    except Exception:
        pass
    return url


def _is_instagram_video_path(url: str) -> bool:
    """True when the URL path itself says video (/reel/, /reels/, /tv/).
    Needed because Instagram's crawler page for a reel does NOT reliably carry
    og:video — verified live 2026-07-24, a reel came back with og:image only —
    so the og:video guard alone would misfile reels as photos."""
    try:
        path = urlparse(url).path.lower()
    except Exception:
        return False
    return any(seg in path for seg in ("/reel/", "/reels/", "/tv/"))


_VIDEO_MEDIA_EXT_RE = re.compile(r"\.(?:mp4|m4v|mov|webm)(?:[?#]|$)", re.I)


def _is_video_media_url(url: str) -> bool:
    """True when a CDN media URL points at a video container rather than a still.
    Used to type gallery-dl's per-entry URLs — it returns the post's real files,
    so a reel arrives as an .mp4 and must not be filed as a picture."""
    try:
        return bool(_VIDEO_MEDIA_EXT_RE.search(urlparse(url or "").path))
    except Exception:
        return False


def _parse_gallery_dl_dump(text: str) -> tuple[list[str], str] | None:
    """ALL full-size image URLs + caption out of `gallery-dl -j` output.

    The dump is a JSON array of [type, ...] entries; type 3 = a downloadable
    URL with its metadata dict (description holds the caption). A carousel yields
    one type-3 entry PER slide, so we collect them all (ordered) instead of just
    the first — that is what makes the whole gallery land. Defensive by
    construction — any shape surprise returns None, never raises."""
    try:
        entries = json.loads(text)
        urls: list[str] = []
        caption = ""
        for entry in entries:
            if (
                isinstance(entry, list)
                and len(entry) >= 3
                and entry[0] == 3
                and isinstance(entry[1], str)
                and entry[1].startswith("http")
            ):
                urls.append(entry[1])
                if not caption:
                    meta = entry[2] if isinstance(entry[2], dict) else {}
                    caption = str(meta.get("description") or "")
        if urls:
            return urls, caption
    except Exception:
        pass
    return None


async def _instagram_gallery_dl(url: str) -> tuple[list[str], str] | None:
    """All full-size image URLs + caption via gallery-dl and the ADR-012 cookie
    jar. None when there is no Instagram login, the tool is missing (dev venv),
    or extraction fails — the caller falls down the tier ladder.

    The test is for an Instagram LOGIN, not for a cookie file. Those are not
    the same thing and the difference is not free: the jar is shared with every
    other host, so a YouTube cookie made `cookies_present()` true and this ran
    a subprocess that could not possibly authenticate, on every Instagram save,
    before the browser tiers did the work anyway."""
    from backend.core.app_settings import get_cookies_path
    from backend.core.instagram_login import _has_ig_session

    if not _has_ig_session():
        return None
    try:
        proc = await asyncio.create_subprocess_exec(
            "gallery-dl", "-j", "--cookies", str(get_cookies_path()), url,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=45)
        except asyncio.TimeoutError:
            proc.kill()
            return None
        if proc.returncode != 0 or not out:
            return None
        return _parse_gallery_dl_dump(out.decode("utf-8", "replace"))
    except (FileNotFoundError, OSError, NotImplementedError):
        # Tool missing (dev venv) or the running event loop can't spawn
        # subprocesses — fall down the ladder instead of failing the save.
        return None


def _instagram_needs_cookies(url: str, domain: str) -> dict:
    """Graceful fallback when every IG tier is blocked: a real LINK memo (never a
    dead 'video' card) whose description tells the user to connect Instagram.
    Retryable — once a session exists, re-saving resolves it fully."""
    log.info("instagram unresolved (login/rate-limit): %s", url)
    return {
        "title": "Instagram post",
        "description": (
            "Couldn't pull this Instagram post — Instagram now requires a login "
            "to read post media. Connect Instagram in Settings, then save the "
            "link again to pull the photo(s)."
        ),
        "content_text": url,
        "source_url": canonical_source_url(url),
        "source_domain": domain,
        "source_favicon": None,
        "resolve_tier": IG_TIER_BLOCKED,
        "thumbnail_path": "",
        "type": "link",
    }


# The tiers of the Instagram ladder, best to worst. Stored on every memo the
# resolver produces (`resolve_tier`) so the degradation is visible: the API
# tiers carry the real caption, author and every carousel slide, while the
# browser tiers only see what the page will show a logged-out visitor. Ordered
# — `IG_TIERS.index(...)` is the quality rank, and everything from
# IG_FALLBACK_TIERS down is what Settings warns about.
IG_TIER_API_ANON = "instagram:api-anon"
IG_TIER_API_COOKIE = "instagram:api-cookie"
IG_TIER_GALLERY_DL = "instagram:gallery-dl"
IG_TIER_BROWSER_SNIFF = "instagram:browser-sniff"
IG_TIER_BROWSER_RENDER = "instagram:browser-render"
IG_TIER_BLOCKED = "instagram:blocked"

IG_TIERS = (
    IG_TIER_API_ANON,
    IG_TIER_API_COOKIE,
    IG_TIER_GALLERY_DL,
    IG_TIER_BROWSER_SNIFF,
    IG_TIER_BROWSER_RENDER,
    IG_TIER_BLOCKED,
)

# Tiers reached without an Instagram login. Worth SAYING — connecting an
# account is faster and steadier — but no longer worth an alarm: since the
# browser tiers learned to read the caption and walk the whole carousel, a save
# that lands here comes back with its words and its pictures. Verified on a
# live post, 2026-09-09: ten slides and the full caption, from browser-render.
IG_NO_SESSION_TIERS = frozenset({IG_TIER_BROWSER_SNIFF, IG_TIER_BROWSER_RENDER})

# The tier that means the save actually failed. Everything above it produces a
# usable memo; this one produces a bookmark saying "connect Instagram". It is
# the only Instagram outcome that deserves a warning.
IG_FAILED_TIERS = frozenset({IG_TIER_BLOCKED})

# Every tier that did not reach the API. Kept because the canary and older
# callers ask "did this reach the good path", which is still a real question —
# it is just not the same question as "is anything wrong".
IG_FALLBACK_TIERS = IG_NO_SESSION_TIERS | IG_FAILED_TIERS


# Instagram writes the author and the whole caption into its OpenGraph tags and
# serves them to a logged-out visitor, which is the one thing the browser tiers
# below were throwing away. They hardcoded `title="Instagram post"` with an empty
# description, so every save that fell past the media-info API arrived with no
# words at all — the shape of it verified on a live post on 2026-09-09, where
# og:title carried the full caption while the memo held nothing.
#
#   og:title        Anna Louise Gille on Instagram: "<caption>"
#   og:description  3,416 likes, 79 comments - annalouisegille on <date>: "<caption>".
#
# The caption is what sits inside the quotes; the handle is the word before
# " on " in og:description. Both are best-effort — a page shape that no longer
# matches gives back empty strings and the caller keeps its old fallback.
_IG_OG_QUOTED = re.compile(r'[:—-]\s*[\"“”](.+)[\"“”]\s*\.?\s*$', re.S)
_IG_OG_HANDLE = re.compile(r'[-–—]\s*([A-Za-z0-9._]{2,30})\s+on\s', re.S)


# A rolling count of how the caption read went, kept in memory. Small on
# purpose: it exists to answer "did our reading of Instagram break?", which is
# a question about the last few saves, not about the library's history. Lost on
# restart, which is correct — a fresh process has no evidence either way.
_IG_CAPTION_READS: list[bool] = []
_IG_CAPTION_WINDOW = 20


def _note_caption_parse(failed: bool) -> None:
    _IG_CAPTION_READS.append(failed)
    del _IG_CAPTION_READS[:-_IG_CAPTION_WINDOW]


def caption_parse_health() -> dict:
    """Is openMemo still able to read an Instagram caption?

    Counts only reads where the answer was knowable: the page named an author,
    so the post was visible, and the caption either came back or did not. A
    post that genuinely has no caption never reaches the counter, which is what
    lets a rate mean something — the base rate of captionless posts in a real
    library is around one in twelve, and this is not measuring that.

    `broken` needs several reads before it will say anything, because one odd
    post is not a platform change.
    """
    reads = list(_IG_CAPTION_READS)
    failed = sum(1 for r in reads if r)
    return {
        "checked": len(reads),
        "failed": failed,
        "broken": len(reads) >= 5 and failed == len(reads),
    }


def _instagram_text_from_html(html: str) -> dict:
    """`_instagram_text_from_og` for a page we already have the HTML of.

    Never raises: this runs on whatever a stealth render happened to settle on,
    and a missing caption must degrade to the old titleless memo, not an error.
    """
    if not html:
        return {"caption": "", "username": ""}
    try:
        soup = BeautifulSoup(html, "html.parser")
        return _instagram_text_from_og(
            _meta(soup, "og:title", "og:title"),
            _meta(soup, "og:description", "og:description")
            or _meta(soup, "description", "description"),
        )
    except Exception:
        return {"caption": "", "username": ""}


def _og_offers_a_caption(og_title: str, og_desc: str) -> bool:
    """Do these tags contain a caption at all, whatever shape it is in?

    Instagram introduces a caption after the author-and-date clause, normally
    in quotes. A post with no caption ends at the date:

        with     3,416 likes, 79 comments - someone on August 21, 2026: "words"
        without  3 likes, 0 comments - someone on May 1, 2026

    Quotes alone are not enough to test for, because dropping them is one of
    the rewordings this is meant to survive. So a colon introducing anything at
    all, after an author clause, counts as an offer too.
    """
    for text in (og_title, og_desc):
        t = (text or "").strip()
        if not t:
            continue
        if any(q in t for q in '"“”'):
            return True
        m = re.search(r":\s*\S", t)
        if m and " on " in t[: m.start()]:
            return True
    return False


def _instagram_text_from_og(og_title: str, og_desc: str) -> dict:
    """Author handle + caption for an Instagram post, read from its OG tags.

    Returns `{"caption": str, "username": str, "parse_failed": bool}`.

    `parse_failed` is the alarm this feature was missing. A post with no
    caption and a caption openMemo could not read produce the identical memo —
    filed under "@someone" with no words — so nothing downstream can tell a
    normal empty post from the day Meta rewords its tags and every save goes
    quiet. Here, and only here, the difference is visible: the page named an
    author, so it IS a post we can see, and the caption pattern still found
    nothing. That is not a captionless post, that is a parser that has stopped
    matching.

    The regex is one pattern doing all the work, and it is brittle by nature.
    Verified against wording variants on 2026-09-09: a trailing " | Instagram",
    a dropped colon, an ellipsis instead of the closing quote — each one yields
    an empty caption today, silently.
    """
    caption = ""
    for candidate in (og_title, og_desc):
        m = _IG_OG_QUOTED.search(candidate or "")
        if m:
            caption = m.group(1).strip()
            break
    # A post with no caption still names its author, and "Reel by @who" beats
    # "Instagram post" on a wall of cards.
    username = ""
    m = _IG_OG_HANDLE.search(og_desc or "")
    if m:
        username = m.group(1)
    elif og_title and " on Instagram" in og_title:
        username = og_title.split(" on Instagram")[0].strip()

    # Three ways to end up with no caption, and only one of them is a fault:
    #
    #   the page named nobody          we could not read it at all — a wall, a
    #                                  dead post. A different problem, own tier.
    #   the tags offer no caption      the post genuinely has none. About one
    #                                  post in twelve; never an alarm.
    #   the tags offer one and the     the pattern has stopped matching. THIS.
    #   pattern found nothing
    #
    # The middle case is what makes a naive "no words = broken" counter useless,
    # so the test is whether the tags were OFFERING a caption to read.
    parse_failed = (
        bool(username)
        and not caption
        and _og_offers_a_caption(og_title, og_desc)
    )
    if parse_failed:
        _note_caption_parse(failed=True)
        log.warning(
            "instagram: read the author but not the caption — the OG wording may "
            "have changed. og:title=%r",
            (og_title or "")[:160],
        )
    elif caption:
        _note_caption_parse(failed=False)
    return {"caption": caption, "username": username, "parse_failed": parse_failed}


def _instagram_titles(text: dict, fallback: str = "Instagram post") -> dict:
    """The title/description/content_text triple for a caption we just read."""
    caption = (text.get("caption") or "").strip()
    username = (text.get("username") or "").strip()
    title = (caption.splitlines()[0].strip() if caption else "")
    if not title:
        title = f"@{username}" if username else fallback
    return {
        "title": title,
        "description": caption[:500],
        "content_text": caption,
    }


def _instagram_from_info(info: dict, url: str, domain: str, tier: str) -> dict:
    """A memo dict from a normalized media record (`core.instagram._normalize`).

    One shape for every tier that reads Instagram's own media record, whether
    it came from the media-info API or out of the rendered page: a carousel is
    a gallery whose clip slides carry `video_url` (what `cache_gallery_clips`
    downloads), a lone clip is a video memo, anything else a photo."""
    caption = info.get("caption") or ""
    base = {
        "title": info.get("title") or "Instagram post",
        "description": caption[:500],
        "content_text": caption,
        "source_url": canonical_source_url(url),
        "source_domain": domain,
        "source_favicon": None,
        "resolve_tier": tier,
        # Signed CDN URLs expire (oe=) — ingest.cache_thumbnail localizes the
        # thumbnail right after save so the memo survives the post's deletion.
        "thumbnail_path": info.get("thumbnail") or "",
    }
    if info.get("media_type") == "carousel":
        base["gallery"] = info.get("gallery")
        base["type"] = "image"
    elif info.get("media_type") == "video":
        base["video_description"] = caption
        base["type"] = "video"
    else:
        base["type"] = "image"
    return base


async def _instagram_resolve(url: str, domain: str) -> dict:
    """Resolve any Instagram post (photo / carousel / video) to a memo dict.

    Tier ladder, cheapest-first (see core/instagram.py for the API details):
      1. guest media-info API, no cookies   — works from a "warm" IP
      2. guest media-info API + cookie jar  — a logged-in session is trusted
         even from a rate-limited IP (yt_cookies.txt: ADR-012 + in-app login)
      3. gallery-dl + cookies                — all carousel slides, full-res
      4. headless logged-in DOM grab         — single largest rendered image
      5. graceful needs-login LINK memo      — never a dead card
    A carousel becomes a `gallery` (type=image, first slide = thumbnail); a
    single photo is type=image; a single video keeps the video/embed shape with
    a real poster. Always returns a dict (never None) — the caller stores it."""
    from backend.core.app_settings import get_cookies_path
    from backend.core.instagram import fetch_media_info
    from backend.core.instagram_login import _has_ig_session

    fav = None
    # An Instagram login, not "some cookie file exists". The jar holds cookies
    # for every host openMemo has ever touched, so a YouTube session made the
    # old test true and tier 2 went out to be refused on every single save.
    cookies = get_cookies_path() if _has_ig_session() else None

    # Tiers 1–2: the guest media-info API (anonymous, then with the session jar).
    info = await fetch_media_info(url)
    tier = IG_TIER_API_ANON
    if info is None and cookies is not None:
        info = await fetch_media_info(url, cookies_path=cookies)
        tier = IG_TIER_API_COOKIE
    if info is not None:
        return _instagram_from_info(info, url, domain, tier)

    # Tier 3 — gallery-dl (cookies): all carousel slides, uncropped.
    full = await _instagram_gallery_dl(url)
    if full and full[0]:
        urls, caption = full
        # gallery-dl hands back whatever the post holds — an mp4 for a reel, a
        # jpg for a photo. Typing every entry "image" made a reel's mp4 the
        # memo's thumbnail_path, which cache_thumbnail then refused (not an
        # image content-type), leaving a remote, expiring URL behind.
        slides = [
            {"url": u, "type": "video" if _is_video_media_url(u) else "image"}
            for u in urls
        ]
        stills = [s["url"] for s in slides if s["type"] == "image"]
        # No still anywhere = a video post (a lone reel, or an all-clip
        # carousel). It becomes a VIDEO memo — one playable, downloaded file —
        # instead of a "gallery" of mp4 URLs that nothing can render and that
        # expire in place. A mixed post keeps its gallery: the stills carry it.
        all_video = bool(slides) and not stills
        return {
            "title": (caption.splitlines()[0].strip() if caption else "") or "Instagram post",
            "description": caption[:500],
            "content_text": caption,
            "source_url": canonical_source_url(url),
            "source_domain": domain,
            "source_favicon": fav,
            "resolve_tier": IG_TIER_GALLERY_DL,
            # An all-video post has no still to show — localize_memo_task
            # extracts an ffmpeg frame once the file lands, so leave it empty
            # rather than parking an mp4 URL in the thumbnail slot (cache_thumbnail
            # rejects non-images, so that URL would just rot there).
            "thumbnail_path": stills[0] if stills else "",
            "gallery": None if all_video else (slides if len(slides) > 1 else None),
            "video_description": caption if all_video else None,
            "type": "video" if all_video else "image",
        }

    # Tier 4 — one stealth-browser pass that answers BOTH questions at once:
    # is there a video on the wire, and what is the largest still? Instagram
    # plays a reel for logged-out visitors even while the guest API refuses us,
    # so this is the tier that keeps a reel a VIDEO. It used to grab the largest
    # image and hardcode type=image — which turned every reel into a memo of its
    # poster frame that no download path would ever touch (that was the bug).
    sniff_image = ""
    try:
        from backend.core.sniff_media import sniff_media

        # Scoped to the post: an Instagram permalink page carries a grid of
        # OTHER posts, and an unscoped sniff will happily report a neighbour's
        # reel as this photo post's video.
        probe = await sniff_media(
            url, want_image=True, scope_permalink=canonical_source_url(url)
        ) or {}
        sniff_image = probe.get("thumbnail_url") or probe.get("main_image") or ""
        if probe.get("media_url"):
            # The sniff answers "is there a clip", not "what does it say", so the
            # words come from a separate crawler-UA fetch of the OG tags. Meta
            # serves those to link-preview bots with no login wall, which is why
            # this costs one cheap request rather than a second render.
            og = await _fetch_og_meta(url, user_agent=_CRAWLER_UA)
            titles = _instagram_titles(
                _instagram_text_from_og(og.get("title") or "", og.get("description") or "")
            )
            return {
                **titles,
                "video_description": titles["content_text"],
                "source_url": canonical_source_url(url),
                "source_domain": domain,
                "source_favicon": fav,
                "resolve_tier": IG_TIER_BROWSER_SNIFF,
                "thumbnail_path": sniff_image,
                "type": "video",
            }
    except Exception:
        pass

    # Tier 4b — a photo post: page the carousel. The media-info API is the only
    # tier that hands over a sidecar's slide list, so without a session a
    # multi-photo post used to arrive as whichever single image the render
    # happened to grab. Walking the stage recovers the whole set, which is what
    # the gallery viewer (memo page + lightbox) has been waiting for. A
    # single-image post pages nowhere and costs nothing extra. The URL path is
    # the last video signal left: a /reel|/tv permalink is a video whatever the
    # render found.
    try:
        from backend.core.headless import render_page

        # Scoped to the post. Without the permalink the render reads the whole
        # page — the post plus the grid of other posts around it — and the
        # caption never comes back at all, because `post_text` is only collected
        # for a scope. That was one half of "Instagram stopped pulling titles".
        rendered = await render_page(
            url,
            want_main_image=True,
            want_gallery=True,
            scope_permalink=canonical_source_url(url),
        ) or {}
        # The page's own media record first. It names every slide and says
        # which are clips, with a downloadable MP4 for each; the stage walk
        # below can only see pictures, so a clip slide reaches it as its cover
        # frame and the clip is lost. Same shape as the API tier, so the clips
        # download through the same path.
        from backend.core.instagram import media_from_page

        page_info = media_from_page(rendered.get("html") or "", url)
        if page_info is not None:
            return _instagram_from_info(page_info, url, domain, IG_TIER_BROWSER_RENDER)
        # The sniff pass already saw a still on this page; keep it as the floor
        # so a flaky second render can never downgrade a resolved post to the
        # needs-login bookmark below.
        main_img = rendered.get("main_image") or sniff_image
        slides = rendered.get("slides") or []
        if main_img:
            text = _instagram_text_from_html(rendered.get("html") or "")
            base = {
                **_instagram_titles(text),
                "source_url": canonical_source_url(url),
                "source_domain": domain,
                "source_favicon": fav,
                "resolve_tier": IG_TIER_BROWSER_RENDER,
                "thumbnail_path": main_img,
                "type": "video" if _is_instagram_video_path(url) else "image",
            }
            if base["type"] == "video":
                base["video_description"] = base["content_text"]
            if len(slides) > 1 and base["type"] == "image":
                base["gallery"] = [{"url": u, "type": "image"} for u in slides]
                base["thumbnail_path"] = slides[0]
            return base
    except Exception:
        pass

    # Tier 5 — nothing worked: a clean, retryable needs-login link.
    return _instagram_needs_cookies(url, domain)


async def _fetch_og_meta(url: str, user_agent: str | None = None) -> dict:
    """Last-resort metadata extractor: fetch the page with a browser UA and
    parse OpenGraph / Twitter card / <title> tags.

    Used when both yt-dlp and Microlink fail (Microlink rate limit, free-tier
    flake, regional block). No third-party dependency, no API key.
    `user_agent` overrides the browser UA for hosts that only serve OG tags to
    link-preview crawlers (Instagram — see _CRAWLER_UA).
    """
    headers = {
        "User-Agent": user_agent or _BROWSER_UA_HTML,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }
    try:
        async with httpx.AsyncClient(
            timeout=15.0, follow_redirects=True, headers=headers
        ) as client:
            resp = await client.get(url)
            if resp.status_code >= 400 or not resp.text:
                return {}
            soup = BeautifulSoup(resp.text, "html.parser")
    except Exception:
        return {}

    def _meta(prop: str, attr: str = "property") -> str:
        tag = soup.find("meta", attrs={attr: prop})
        if tag and tag.get("content"):
            return tag["content"].strip()
        return ""

    title = (
        _meta("og:title")
        or _meta("twitter:title", "name")
        or (soup.title.get_text().strip() if soup.title else "")
    )
    description = (
        _meta("og:description")
        or _meta("twitter:description", "name")
        or _meta("description", "name")
    )
    thumbnail = (
        _meta("og:image")
        or _meta("og:image:secure_url")
        or _meta("twitter:image", "name")
        or _meta("twitter:image:src", "name")
        # No og:image at all is normal on a client-rendered storefront; the
        # preloaded hero is the picture the page is actually about.
        or _preload_image(soup)
    )
    # og:video presence distinguishes a video page from a photo page on hosts
    # where both carry og:image (Instagram — a reel's og:image is its poster).
    video_url = _meta("og:video") or _meta("og:video:url") or _meta("og:video:secure_url")

    return {
        "title": title,
        "description": description,
        "thumbnail_path": thumbnail,
        "video_url": video_url,
        # The canonical permalink. A share-sheet link (threads.com/share/<code>)
        # carries no author and no post id, and this is the only place the real
        # one is handed over without following the redirect a second time.
        "og_url": _meta("og:url"),
    }


def _bot_wall_memo(url: str, domain: str) -> dict:
    """A link memo for a page guarded by an interactive human-verification wall.

    Saved as a plain, honest bookmark rather than a scrape of the CAPTCHA. The
    description is the instruction, because that is the only place the user
    reads: openMemo cannot finish a slider puzzle, the extension does not have
    to (the tab it reads is already past it)."""
    return {
        "title": url,
        "description": (
            f"Saved as a link -- {domain} answered with a human-verification puzzle "
            "(slider / rotate / press-and-hold), which no automated fetch can finish. "
            "To capture the page itself, open it in your browser, clear the puzzle, "
            "then save it with the openMemo extension."
        ),
        "content_text": url,
        "source_url": url,
        "source_domain": domain,
        "source_favicon": None,
        "thumbnail_path": "",
        "type": "link",
        "resolve_tier": "blocked:bot-wall",
    }


async def _minimal_link(
    url: str, domain: str | None = None, scope_permalink: str | None = None
) -> dict:
    """Resolve a memo for a URL the plain fetch could not read -- hardest path last.

    Chain: headless browser (renders past Cloudflare/JS challenges, returns full
    title + image + content) -> direct OpenGraph scrape (cheap, for pages that
    only needed a browser UA) -> a `preview_unavailable` card so a save never
    dead-ends. No Microlink / third-party API.

    `scope_permalink` narrows the render to the post that permalink names and
    hands back what the POST holds under `_post_media` / `_post_text` /
    `_scoped`. One render answers both questions -- what does this page say, and
    which media on it is actually this post's -- so a caller does not pay for a
    second browser pass to find out."""
    from urllib.parse import urlparse as _up
    if not domain:
        domain = _up(url).netloc.lstrip("www.")

    # 1) Real browser -- beats antibot walls, returns full content when it can.
    # On a photo page (FB/IG/X photo, …) the platform serves a generic og:image
    # to scrapers but renders the real photo in the DOM, so ask for the largest
    # rendered image and prefer it. General: keyed off the centralized
    # _url_media_hint, no per-host code.
    is_photo = _url_media_hint(url) == "image"
    # What the SCOPED read found, kept apart from the parse of the page around
    # it. These two answer different questions and they fail independently: the
    # scope can read the post's own subtree perfectly while the body text of the
    # surrounding page is a cookie banner. Held here so every return path below
    # can carry them, because the one that could not is what threw five photos
    # away. See the consent branch.
    extras: dict = {"_post_media": [], "_post_text": "", "_scoped": False}
    try:
        from backend.core.headless import render_page

        rendered = await render_page(
            url, want_main_image=is_photo, scope_permalink=scope_permalink
        )
        if rendered:
            extras = {
                "_post_media": rendered.get("post_media") or [],
                "_post_text": rendered.get("post_text") or "",
                "_scoped": bool(rendered.get("scoped")),
            }
            # The scope found nothing and the page still holds the answer.
            # A logged-out browser gets a login wall on a Facebook group post,
            # so there is no post subtree to narrow to and the DOM scope can
            # only fail — while the payload inside that same walled page names
            # the post's whole photo set. Read it before falling through to
            # `classify_media`, whose no-evidence answer on a video host is
            # `video`, which is how a four-photo album was pulled as a video
            # five times over. Anchored on this post's id, so a neighbour's
            # photos are never the answer. No-op off Facebook.
            if not extras["_scoped"] and not extras["_post_media"]:
                from backend.core.facebook import album_photos

                album = album_photos(rendered.get("html") or "", url)
                if album:
                    print(
                        f"[extract] {domain} served a wall, not the post; its "
                        f"payload names {len(album)} photo(s) — using those"
                    )
                    extras["_post_media"] = album
        # An interactive puzzle (Temu, DataDome, PerimeterX) rendered instead of
        # the page. Its DOM parses perfectly well — into a memo titled "Verify"
        # with the CAPTCHA's own artwork as the thumbnail. Stop here and file an
        # honest link card instead (OPNMMO-0054); the browser extension reads
        # the page out of the user's already-solved tab.
        if rendered and rendered.get("bot_wall"):
            return _bot_wall_memo(url, domain)
        if rendered and rendered.get("html"):
            parsed = _parse_html(rendered["html"], url, url, domain)
            # A cookie-consent gate parses perfectly — into a memo whose body is
            # the site's cookie policy and whose title is the site's name. A
            # Threads carousel arrived that way on 2026-08-30. Drop the parse and
            # let the OpenGraph scrape below answer instead; Meta serves real
            # tags to a link-preview crawler with no gate in front of them.
            if parsed is not None and _looks_like_consent_gate(
                parsed.get("content_text") or ""
            ):
                print(f"[extract] {domain} served a cookie-consent gate, not the page")
                parsed = None
                # Only the TEXT is the cookie policy. The scoped read is a
                # different question with a different answer, and on the live
                # memo this cost five photographs: the scope had already walked
                # the post's own subtree and come back with 5 full-size stills
                # (`scoped=True media=5`), and every one was dropped here
                # because the page WRAPPED AROUND the post carried a consent
                # banner. Nothing downstream then saw any media, so
                # `classify_media` answered `video` from the domain and sent the
                # downloader after the song attached to the album.
                if extras["_post_media"]:
                    print(
                        f"[extract] keeping {len(extras['_post_media'])} item(s) the "
                        f"scoped read found behind that gate"
                    )
            main_img = rendered.get("main_image")
            if parsed is None and is_photo and main_img:
                # Photo page with no usable OG/text in the rendered DOM (FB/IG
                # inject OG tags server-side for scrapers only). Keep the real
                # image and borrow title/description from the scraper HTML so
                # the memo isn't titled with its own raw URL.
                og = await _fetch_og_meta(url)
                parsed = {
                    "title": og.get("title") or url,
                    "description": og.get("description") or "",
                    "content_text": og.get("description") or "",
                    "content_raw": "",
                    "source_url": url,
                    "source_domain": domain,
                    "source_favicon": None,
                    "thumbnail_path": "",
                    "type": "link",
                }
            if parsed is not None:
                if is_photo and main_img:
                    parsed["thumbnail_path"] = main_img
                # Private keys -- the caller pops these before a memo is built.
                parsed.update(extras)
                return parsed
    except Exception:
        pass

    # 2) Direct OG scrape (browser UA) -- for pages that block only the API path.
    enrichment = await _fetch_og_meta(url)

    # Nothing at all came back. Meta hands a logged-out browser a wall (HTTP 400
    # on a post permalink, verified 2026-09-05) while serving full OpenGraph to
    # a link-preview crawler with no gate in front of it, which is the
    # difference between a memo titled "KEIN" with the album's own cover and one
    # titled with its raw URL. Host-blind: a site that does not special-case
    # crawlers answers this identically, and it only costs a request on a path
    # that has already failed.
    if not (enrichment.get("title") or enrichment.get("thumbnail_path")):
        crawled = await _fetch_og_meta(url, user_agent=_CRAWLER_UA)
        if crawled.get("title") or crawled.get("thumbnail_path"):
            enrichment = crawled

    has_meta = bool(enrichment.get("title") or enrichment.get("thumbnail_path"))
    description = enrichment.get("description") or (
        "" if has_meta else f"Preview unavailable -- {domain} blocked metadata extraction. Open the original to view."
    )
    return {
        "title": enrichment.get("title") or url,
        "description": description,
        "content_text": enrichment.get("description") or url,
        "source_url": url,
        "source_domain": domain,
        "source_favicon": None,
        "thumbnail_path": enrichment.get("thumbnail_path") or "",
        "type": "link",
        # The scraped card is the best TEXT available once the render was
        # unusable. It says nothing about what the post holds, so a scoped read
        # that did succeed still travels with it. `type` here is a placeholder
        # the caller overwrites from exactly that evidence.
        **extras,
    }
