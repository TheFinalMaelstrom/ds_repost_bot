import asyncio
from dataclasses import dataclass, field
import html as html_lib
import io
import json
import os
import re
import shutil
import tempfile
import time
import unicodedata

import aiohttp
import discord
from discord import Message
from PIL import Image, ImageOps

from .config import (
    ARCHIVE_PRUNE_GUILD_ID,
    BLUR_ROLE_ID,
    GEMINI_DEFAULT_MODEL,
    GEMINI_FALLBACK_MODELS,
    RAW_TWEET_URL_RE,
    TRANSLATION_CACHE_MAX,
    TRANSLATION_CACHE_TTL,
    TWITTER_ACCENT_COLOR,
    TWITTER_API_UA,
    TWITTER_CACHE_MAX,
    TWITTER_CACHE_TTL,
    TWITTER_MEDIA_PER_PAGE,
    TWITTER_QUOTE_ACCENT_COLOR,
    TWITTER_STITCH_MAX_HEIGHT,
    TWITTER_STITCH_MAX_IMAGES,
    TWITTER_STITCH_MAX_WIDTH,
)
from .utils import (
    _is_link_spoilered,
    build_batch_reply_chunks,
    extract_link_matches,
    fix_social_links,
    format_masked_link,
    has_blur_emoji,
    is_problem_child,
)

# Max characters allowed across all TextDisplay components in a Components V2 message
_V2_MAX_TEXT_BUDGET = 3900

_STRIP_URL_MENTION_RE = re.compile(r'https?://\S+|@[A-Za-z0-9_]+')


@dataclass
class TweetMedia:
    kind: str  # "image" | "video" | "gif"
    url: str
    thumbnail_url: str | None = None
    alt_text: str | None = None
    width: int | None = None
    height: int | None = None


@dataclass
class TweetData:
    tweet_id: str
    url: str
    author_name: str
    author_handle: str
    author_avatar: str | None = None
    text: str = ""
    media: list[TweetMedia] = field(default_factory=list)
    quote: "TweetData | None" = None
    nested_quote_url: str | None = None
    possibly_sensitive: bool = False
    date_epoch: int | None = None
    lang: str = ""
    source: str = ""


class SmallThumbnail(discord.ui.Thumbnail):
    """discord.ui.Thumbnail with Discord's Dec 2026 'size' field (4=Small, 3=Medium, 2=Med Resp, 1=Large, 0=Large Resp)."""

    def __init__(self, *args, size: int = 4, **kwargs):
        super().__init__(*args, **kwargs)
        self._size = size

    def to_component_dict(self):
        payload = super().to_component_dict()
        payload["size"] = self._size
        return payload


def _upgrade_avatar_url(url: str | None) -> str | None:
    if not url or not url.startswith(("http://", "https://")):
        return None
    return re.sub(r'_normal(\.(?:jpg|jpeg|png|webp))(?:\?|$)', r'_bigger\1', url)


def _clean_text(text: str | None) -> str:
    if not text:
        return ""
    return html_lib.unescape(text).strip()


def _strip_trailing_tco(text: str, has_attachment: bool) -> str:
    if not text or not has_attachment:
        return text
    return re.sub(r'(?:\s*https?://t\.co/[A-Za-z0-9]+\s*)+$', '', text).strip()


def _truncate(text: str, limit: int) -> str:
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    if limit <= 1:
        return "…"
    return text[: limit - 1].rstrip() + "…"


def _parse_vxtwitter(data: dict, fallback_id: str) -> TweetData | None:
    if not isinstance(data, dict):
        return None
    if not data.get("user_screen_name") and not data.get("tweetID"):
        return None

    tweet_id = str(data.get("tweetID") or fallback_id)
    handle = str(data.get("user_screen_name") or "i")
    name = _clean_text(data.get("user_name")) or handle
    avatar = _upgrade_avatar_url(data.get("user_profile_image_url"))
    url = f"https://x.com/{handle}/status/{tweet_id}"

    media_items: list[TweetMedia] = []
    media_ext = data.get("media_extended") or []
    if isinstance(media_ext, list) and media_ext:
        for m in media_ext:
            if not isinstance(m, dict) or not m.get("url"):
                continue
            raw_type = str(m.get("type") or "").lower()
            if raw_type in ("gif", "animated_gif"):
                kind = "gif"
            elif raw_type == "video":
                kind = "video"
            else:
                kind = "image"

            size = m.get("size") or {}
            media_items.append(
                TweetMedia(
                    kind=kind,
                    url=str(m["url"]),
                    thumbnail_url=m.get("thumbnail_url"),
                    alt_text=_clean_text(m.get("altText")) or None,
                    width=size.get("width"),
                    height=size.get("height"),
                )
            )
    else:
        for m_url in data.get("mediaURLs") or []:
            if not isinstance(m_url, str) or not m_url.startswith("http"):
                continue
            if "tweet_video" in m_url:
                kind = "gif"
            elif m_url.lower().split("?")[0].endswith(".mp4"):
                kind = "video"
            else:
                kind = "image"
            media_items.append(TweetMedia(kind=kind, url=m_url))

    quote: TweetData | None = None
    nested_quote_url: str | None = None
    raw_qrt = data.get("qrt")
    if isinstance(raw_qrt, dict):
        qrt_id = str(raw_qrt.get("tweetID") or "")
        quote = _parse_vxtwitter(raw_qrt, qrt_id)
        if quote and raw_qrt.get("qrtURL"):
            quote.nested_quote_url = str(raw_qrt["qrtURL"])
    elif data.get("qrtURL"):
        nested_quote_url = str(data["qrtURL"])

    date_epoch = data.get("date_epoch")
    return TweetData(
        tweet_id=tweet_id,
        url=url,
        author_name=name,
        author_handle=handle,
        author_avatar=avatar,
        text=_strip_trailing_tco(_clean_text(data.get("text")), bool(media_items or quote is not None or nested_quote_url)),
        media=media_items,
        quote=quote,
        nested_quote_url=nested_quote_url,
        possibly_sensitive=bool(data.get("possibly_sensitive")),
        date_epoch=int(date_epoch) if isinstance(date_epoch, (int, float)) else None,
        lang=str(data.get("lang") or "").lower().strip(),
        source="vxtwitter",
    )


def _parse_fxtwitter_v2(data: dict, fallback_id: str) -> TweetData | None:
    if not isinstance(data, dict) or data.get("code") != 200:
        return None
    status = data.get("status")
    if not isinstance(status, dict) or status.get("type") == "tombstone":
        return None

    tweet_id = str(status.get("id") or fallback_id)
    author = status.get("author") or {}
    handle = str(author.get("screen_name") or "i")
    name = _clean_text(author.get("name")) or handle
    avatar = _upgrade_avatar_url(author.get("avatar_url"))
    url = str(status.get("url") or f"https://x.com/{handle}/status/{tweet_id}")

    media_items: list[TweetMedia] = []
    media_obj = status.get("media") or {}
    raw_all = media_obj.get("all") or []
    if not raw_all:
        raw_all = list(media_obj.get("photos") or []) + list(media_obj.get("videos") or [])

    for m in raw_all:
        if not isinstance(m, dict) or not m.get("url"):
            continue
        raw_type = str(m.get("type") or "").lower()
        if raw_type in ("gif", "animated_gif"):
            kind = "gif"
        elif raw_type == "video":
            kind = "video"
        else:
            kind = "image"

        media_items.append(
            TweetMedia(
                kind=kind,
                url=str(m["url"]),
                thumbnail_url=m.get("thumbnail_url"),
                alt_text=_clean_text(m.get("altText") or m.get("alt_text")) or None,
                width=m.get("width"),
                height=m.get("height"),
            )
        )

    quote: TweetData | None = None
    raw_quote = status.get("quote")
    if isinstance(raw_quote, dict) and raw_quote.get("type") != "tombstone":
        quote = _parse_fxtwitter_v2({"code": 200, "status": raw_quote}, str(raw_quote.get("id") or ""))

    created_ts = status.get("created_timestamp")
    return TweetData(
        tweet_id=tweet_id,
        url=url,
        author_name=name,
        author_handle=handle,
        author_avatar=avatar,
        text=_strip_trailing_tco(_clean_text(status.get("text")), bool(media_items or quote is not None)),
        media=media_items,
        quote=quote,
        possibly_sensitive=bool(status.get("possibly_sensitive")),
        date_epoch=int(created_ts) if isinstance(created_ts, (int, float)) else None,
        lang=str(status.get("lang") or "").lower().strip(),
        source="fxtwitter",
    )


_FFMPEG_SEM = asyncio.Semaphore(1)
_GIF_ROLL_GEN: dict[int, int] = {}
_GIF_EDIT_LOCKS: dict[int, asyncio.Lock] = {}
_TWITTER_REPLY_MAP: dict[int, dict] = {}
_TWITTER_REPLY_MAP_MAX = 500


async def _run_ffmpeg_gif(
    input_path: str,
    output_path: str,
    fps: int,
    max_width: int,
    max_colors: int,
    timeout: float = 10.0,
) -> str:
    """
    Runs single-threaded ffmpeg MP4->GIF conversion.
    Returns 'ok', 'timeout', or 'error' so callers never retry after timeout/OOM (-9).
    """
    vf = (
        f"fps={fps},scale='min({max_width},iw)':-1:flags=bilinear,"
        f"split[s0][s1];[s0]palettegen=max_colors={max_colors}:stats_mode=diff[p];"
        f"[s1][p]paletteuse=dither=bayer:bayer_scale=5"
    )
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg",
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-threads",
        "1",
        "-filter_threads",
        "1",
        "-filter_complex_threads",
        "1",
        "-i",
        input_path,
        "-t",
        "15",
        "-vf",
        vf,
        "-loop",
        "0",
        output_path,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        _, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        print("[twitter gif] ffmpeg timed out (falling back to MP4)")
        return "timeout"

    if proc.returncode != 0:
        err = stderr.decode(errors="ignore").strip()[:200]
        print(f"[twitter gif] ffmpeg failed ({proc.returncode}): {err}")
        return "error"
    if os.path.exists(output_path) and os.path.getsize(output_path) > 0:
        return "ok"
    return "error"

def _stitch_images_sync(
    raw_images: list[bytes],
    max_bytes: int,
    max_height: int = TWITTER_STITCH_MAX_HEIGHT,
    max_total_width: int = TWITTER_STITCH_MAX_WIDTH,
) -> bytes | None:
    """
    Stitches multiple images horizontally (left -> right) with matching heights
    and zero gap, encoding as JPEG sized to fit within max_bytes.
    """
    opened: list[Image.Image] = []
    canvas: Image.Image | None = None
    try:
        for raw in raw_images:
            im = Image.open(io.BytesIO(raw))
            im = ImageOps.exif_transpose(im)

            # Flatten transparency onto white; normalize other modes (CMYK/P/L) to RGB
            if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
                rgba = im.convert("RGBA")
                bg = Image.new("RGB", rgba.size, (255, 255, 255))
                bg.paste(rgba, mask=rgba.split()[3])
                rgba.close()
                im.close()
                im = bg
            elif im.mode != "RGB":
                converted = im.convert("RGB")
                im.close()
                im = converted

            # Cap oversized source images immediately to keep RAM bounded
            if im.height > max_height:
                new_w = max(1, round(im.width * max_height / im.height))
                resized = im.resize((new_w, max_height), Image.Resampling.LANCZOS)
                im.close()
                im = resized

            opened.append(im)

        if len(opened) < 2:
            return None

        target_h = min(min(im.height for im in opened), max_height)
        widths = [max(1, round(im.width * target_h / im.height)) for im in opened]
        total_w = sum(widths)

        # Keep total panorama width within a sane viewing/rendering cap
        if total_w > max_total_width:
            scale = max_total_width / total_w
            target_h = max(1, int(target_h * scale))
            widths = [max(1, round(im.width * target_h / im.height)) for im in opened]
            total_w = sum(widths)

        canvas = Image.new("RGB", (total_w, target_h), (255, 255, 255))
        x = 0
        for im, w in zip(opened, widths):
            if im.size != (w, target_h):
                tile = im.resize((w, target_h), Image.Resampling.LANCZOS)
                canvas.paste(tile, (x, 0))
                tile.close()
            else:
                canvas.paste(im, (x, 0))
            x += w

        # Encode as JPEG, stepping down quality (and size if needed) to fit max_bytes
        for scale_step in (1.0, 0.75, 0.56, 0.42):
            if scale_step == 1.0:
                work = canvas
            else:
                new_size = (
                    max(1, int(canvas.width * scale_step)),
                    max(1, int(canvas.height * scale_step)),
                )
                work = canvas.resize(new_size, Image.Resampling.LANCZOS)

            try:
                qualities = (92, 85, 75, 62) if scale_step == 1.0 else (82, 70)
                for q in qualities:
                    buf = io.BytesIO()
                    work.save(buf, format="JPEG", quality=q, optimize=True)
                    data = buf.getvalue()
                    if len(data) <= max_bytes:
                        return data
            finally:
                if work is not canvas:
                    work.close()

        return None
    except Exception as e:
        print(f"[twitter merge] Stitch error: {e}")
        return None
    finally:
        for im in opened:
            im.close()
        if canvas is not None:
            canvas.close()


def _extract_existing_mention_line(message: discord.Message | None) -> str | None:
    """Extracts the trailing '-# ||<@...||` TextDisplay line from an existing Components V2 message."""
    if message is None or not message.components:
        return None
    last_match: str | None = None
    for comp in message.components:
        if isinstance(comp, discord.TextDisplay):
            txt = comp.content or ""
            if txt.startswith("-# ||") and "<@" in txt:
                last_match = txt
    return last_match


def _extract_current_pages(message: discord.Message | None) -> tuple[int, int]:
    """Reads (outer_page, qt_page) from twpginfo:/twqpginfo: button labels like '2/3'."""
    if message is None or not message.components:
        return 0, 0

    outer_page = 0
    qt_page = 0

    def _walk(items):
        nonlocal outer_page, qt_page
        for comp in items:
            if isinstance(comp, discord.Button):
                cid = comp.custom_id or ""
                if comp.label and "/" in comp.label:
                    try:
                        val = max(0, int(comp.label.split("/", 1)[0]) - 1)
                    except ValueError:
                        continue
                    if cid.startswith("twpginfo:"):
                        outer_page = val
                    elif cid.startswith("twqpginfo:"):
                        qt_page = val
            children = getattr(comp, "children", None)
            if children:
                _walk(children)

    _walk(message.components)
    return outer_page, qt_page


def _build_reuse_attachment_map(message: discord.Message | None) -> dict[str, str]:
    """Maps base filename (without SPOILER_ prefix) -> actual Discord attachment filename."""
    if message is None:
        return {}
    mapping: dict[str, str] = {}
    for att in (message.attachments or []):
        base = att.filename.removeprefix("SPOILER_")
        mapping[base] = att.filename

    def _walk(items):
        for comp in items:
            if getattr(comp, "type", None) == discord.ComponentType.media_gallery:
                for item in comp.items:
                    url = getattr(getattr(item, "media", None), "url", "") or ""
                    if "/attachments/" in url or url.startswith("attachment://"):
                        fname = url.split("?", 1)[0].rsplit("/", 1)[-1]
                        if fname:
                            base = fname.removeprefix("SPOILER_")
                            mapping.setdefault(base, fname)
            children = getattr(comp, "children", None)
            if children:
                _walk(children)

    if message.components:
        _walk(message.components)
    return mapping



def _has_translatable_text(tweet: TweetData) -> bool:
    if tweet.text.strip():
        return True
    if tweet.quote and tweet.quote.text.strip():
        return True
    return False


def _is_part_english_or_empty(text: str, lang: str) -> bool:
    """True if this text has no translatable words OR is confidently English."""
    stripped = _STRIP_URL_MENTION_RE.sub("", text or "").strip()
    letters = [ch for ch in stripped if unicodedata.category(ch).startswith("L")]
    if not letters:
        return True
    # Any non-ASCII letter (CJK, Hangul, Cyrillic, Vietnamese/European accents, etc.) -> send to Gemini
    if any(ord(ch) > 127 for ch in letters):
        return False
    # Trust X's language tag so pure-ASCII non-English (Spanish/French/Indonesian/etc.) still translates
    return (lang or "").lower().strip() == "en"


def _is_tweet_fully_english(tweet: TweetData) -> bool:
    """True only if both the main tweet and its quote tweet (if any) are English or wordless."""
    if not _is_part_english_or_empty(tweet.text, tweet.lang):
        return False
    if tweet.quote and not _is_part_english_or_empty(tweet.quote.text, tweet.quote.lang):
        return False
    return True


_LANG_CODE_NAMES = {
    "ar": "Arabic",
    "bg": "Bulgarian",
    "ca": "Catalan",
    "cs": "Czech",
    "da": "Danish",
    "de": "German",
    "el": "Greek",
    "en": "English",
    "es": "Spanish",
    "fa": "Persian",
    "fi": "Finnish",
    "fr": "French",
    "he": "Hebrew",
    "hi": "Hindi",
    "hr": "Croatian",
    "hu": "Hungarian",
    "id": "Indonesian",
    "it": "Italian",
    "ja": "Japanese",
    "ko": "Korean",
    "ms": "Malay",
    "nl": "Dutch",
    "no": "Norwegian",
    "pl": "Polish",
    "pt": "Portuguese",
    "ro": "Romanian",
    "ru": "Russian",
    "sv": "Swedish",
    "th": "Thai",
    "tl": "Tagalog",
    "tr": "Turkish",
    "uk": "Ukrainian",
    "vi": "Vietnamese",
    "zh": "Chinese",
    "zh-cn": "Chinese (Simplified)",
    "zh-tw": "Chinese (Traditional)",
}


def _lang_code_to_name(code: str) -> str:
    norm = (code or "").strip().lower()
    if not norm:
        return ""
    if norm in _LANG_CODE_NAMES:
        return _LANG_CODE_NAMES[norm]
    base = norm.split("-", 1)[0]
    return _LANG_CODE_NAMES.get(base, norm.upper())


class TwitterFixerMixin:
    # ------------------------------------------
    # CACHING
    # ------------------------------------------
    def _get_cached_tweet(self, tweet_id: str) -> TweetData | None:
        entry = self._tweet_cache.get(tweet_id)
        if not entry:
            return None
        data, ts = entry
        if time.monotonic() - ts > TWITTER_CACHE_TTL:
            self._tweet_cache.pop(tweet_id, None)
            return None
        return data

    def _set_cached_tweet(self, tweet_id: str, data: TweetData):
        if len(self._tweet_cache) >= TWITTER_CACHE_MAX:
            self._tweet_cache.pop(next(iter(self._tweet_cache)), None)
        self._tweet_cache[tweet_id] = (data, time.monotonic())

    def _get_cached_translation(self, tweet_id: str) -> dict[str, str] | None:
        entry = self._translation_cache.get(tweet_id)
        if not entry:
            return None
        data, ts = entry
        if time.monotonic() - ts > TRANSLATION_CACHE_TTL:
            self._translation_cache.pop(tweet_id, None)
            return None
        return data

    def _set_cached_translation(self, tweet_id: str, data: dict[str, str]):
        if len(self._translation_cache) >= TRANSLATION_CACHE_MAX:
            self._translation_cache.pop(next(iter(self._translation_cache)), None)
        self._translation_cache[tweet_id] = (data, time.monotonic())

    # ------------------------------------------
    # FETCHING (vxtwitter -> fxtwitter fallback)
    # ------------------------------------------
    async def fetch_tweet(self, tweet_id: str, use_cache: bool = True) -> TweetData | None:
        """
        Fetches normalized tweet JSON:
        1) api.vxtwitter.com/i/status/<id> (primary — handles 18+, >10 media, GIFs)
        2) api.fxtwitter.com/2/status/<id> (fallback if vxtwitter fails or is challenged)
        """
        if use_cache:
            cached = self._get_cached_tweet(tweet_id)
            if cached is not None:
                return cached

        if not self.http_session or self.http_session.closed:
            return None

        headers = {
            "User-Agent": TWITTER_API_UA,
            "Accept": "application/json",
        }

        # 1) Primary: api.vxtwitter.com
        try:
            async with self.http_session.get(
                f"https://api.vxtwitter.com/i/status/{tweet_id}",
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=10),
            ) as resp:
                if resp.status == 200:
                    raw_text = await resp.text(errors="ignore")
                    if raw_text.lstrip().startswith("{"):
                        parsed = _parse_vxtwitter(json.loads(raw_text), tweet_id)
                        if parsed is not None:
                            self._set_cached_tweet(tweet_id, parsed)
                            return parsed
                    else:
                        print(f"[twitter] vxtwitter returned non-JSON for #{tweet_id} (Cloudflare challenge?)")
                else:
                    print(f"[twitter] vxtwitter HTTP {resp.status} for #{tweet_id}")
        except Exception as e:
            print(f"[twitter] vxtwitter error for #{tweet_id}: {e}")

        # 2) Fallback: api.fxtwitter.com v2
        try:
            async with self.http_session.get(
                f"https://api.fxtwitter.com/2/status/{tweet_id}",
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=10),
            ) as resp:
                if resp.status == 200:
                    data = await resp.json(content_type=None)
                    parsed = _parse_fxtwitter_v2(data, tweet_id)
                    if parsed is not None:
                        self._set_cached_tweet(tweet_id, parsed)
                        return parsed
                else:
                    print(f"[twitter] fxtwitter HTTP {resp.status} for #{tweet_id}")
        except Exception as e:
            print(f"[twitter] fxtwitter error for #{tweet_id}: {e}")

        return None

    # ------------------------------------------
    # GEMINI TRANSLATION
    # ------------------------------------------
    async def _translate_tweet_openrouter(self, tweet: TweetData) -> dict[str, str] | None:
        """
        Translates tweet.text (and tweet.quote.text if present) to natural English via OpenRouter.
        Model list is controlled by OPENROUTER_MODELS (comma-separated) or OPENROUTER_MODEL in env,
        defaulting to z-ai/glm-5.3:free -> google/gemma-4-26b-a4b-it:free.
        Returns {"main": str, "quote": str, "source_lang": str, "model": str} or None.
        """
        api_key = os.getenv("OPENROUTER_API_KEY", "").strip()
        if not api_key or not self.http_session or self.http_session.closed:
            return None

        default_models = ["z-ai/glm-5.3:free", "google/gemma-4-26b-a4b-it:free"]
        raw_list = os.getenv("OPENROUTER_MODELS", "").strip()
        single_override = os.getenv("OPENROUTER_MODEL", "").strip()
        if raw_list:
            models_to_try = [m.strip() for m in raw_list.split(",") if m.strip()]
        elif single_override:
            models_to_try = [single_override]
        else:
            models_to_try = default_models
        models_to_try = list(dict.fromkeys(models_to_try))
        if not models_to_try:
            return None

        user_payload = {
            "main": tweet.text or "",
            "quote": tweet.quote.text if tweet.quote else "",
        }
        system_prompt = (
            "Translate the provided social media post fields ('main' and 'quote') into natural English. "
            "Preserve tone, slang, emojis, line breaks, @mentions, hashtags, and URLs. "
            "If a field is already in English or empty, return it as-is. "
            "Also include 'source_lang' with the primary non-English language name in English "
            "(e.g. 'Japanese', 'Vietnamese', 'Chinese', 'Korean', 'Spanish'). "
            "If all text is already in English, set 'source_lang' to 'English'. "
            "If unknown (e.g. only emojis/symbols), set 'source_lang' to ''. "
            "Do not add explanations or commentary. "
            "Respond strictly with a JSON object having keys 'main', 'quote', and 'source_lang'."
        )
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "X-Title": "Discord Repost Bot",
        }

        for model in models_to_try:
            body = {
                "model": model,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": json.dumps(user_payload, ensure_ascii=False)},
                ],
                "temperature": 0.2,
            }
            try:
                async with self.http_session.post(
                    "https://openrouter.ai/api/v1/chat/completions",
                    json=body,
                    headers=headers,
                    timeout=aiohttp.ClientTimeout(total=15),
                ) as resp:
                    raw_body = await resp.text(errors="ignore")
                    if resp.status in (404, 429, 500, 502, 503, 504):
                        print(f"[twitter translate] OpenRouter {model} HTTP {resp.status} (trying next): {raw_body[:180]}")
                        continue
                    if resp.status < 200 or resp.status >= 300:
                        print(f"[twitter translate] OpenRouter {model} HTTP {resp.status}: {raw_body[:200]}")
                        return None
                    data = json.loads(raw_body)
            except Exception as e:
                print(f"[twitter translate] OpenRouter {model} error for #{tweet.tweet_id}: {type(e).__name__}: {e}")
                continue

            choices = data.get("choices") or []
            if not choices:
                continue
            content = str((choices[0].get("message") or {}).get("content") or "").strip()
            if not content:
                continue

            # Strip <think>...</think> blocks or accidental code fences
            content = re.sub(r"<think>.*?</think>", "", content, flags=re.S).strip()
            content = re.sub(r'^```(?:json)?\s*|\s*```$', '', content, flags=re.IGNORECASE).strip()

            json_match = re.search(r"\{.*\}", content, flags=re.S)
            if not json_match:
                print(f"[twitter translate] OpenRouter {model} non-JSON output for #{tweet.tweet_id}")
                continue

            try:
                parsed = json.loads(json_match.group(0))
                actual_model = str(data.get("model") or model)
                short_name = actual_model.split("/")[-1].removesuffix(":free")
                return {
                    "main": str(parsed.get("main") if parsed.get("main") is not None else tweet.text),
                    "quote": str(
                        parsed.get("quote")
                        if parsed.get("quote") is not None
                        else (tweet.quote.text if tweet.quote else "")
                    ),
                    "source_lang": str(parsed.get("source_lang") or "").strip(),
                    "model": f"OpenRouter ({short_name})",
                }
            except Exception as e:
                print(f"[twitter translate] OpenRouter {model} JSON parse error for #{tweet.tweet_id}: {e}")
                continue

        return None

    async def _translate_tweet_deepl(self, tweet: TweetData) -> dict[str, str] | None:
        """
        Translates tweet.text (and tweet.quote.text if present) to English via DeepL API
        in a single batched request. Auto-selects Free (:fx) vs Pro endpoint.
        Returns {"main": str, "quote": str, "source_lang": str, "model": "DeepL"} or None.
        """
        api_key = os.getenv("DEEPL_API_KEY", "").strip()
        if not api_key or not self.http_session or self.http_session.closed:
            return None

        main_needs = bool(tweet.text.strip()) and not _is_part_english_or_empty(tweet.text, tweet.lang)
        quote_needs = (
            tweet.quote is not None
            and bool(tweet.quote.text.strip())
            and not _is_part_english_or_empty(tweet.quote.text, tweet.quote.lang)
        )

        texts: list[str] = []
        keys: list[str] = []
        if main_needs:
            keys.append("main")
            texts.append(tweet.text[:4000])
        if quote_needs and tweet.quote is not None:
            keys.append("quote")
            texts.append(tweet.quote.text[:4000])

        if not texts:
            return {
                "main": tweet.text or "",
                "quote": tweet.quote.text if tweet.quote else "",
                "source_lang": "English",
                "model": "DeepL",
            }

        endpoint = (
            "https://api-free.deepl.com/v2/translate"
            if api_key.endswith(":fx")
            else "https://api.deepl.com/v2/translate"
        )
        body = {
            "text": texts,
            "target_lang": "EN",
        }
        headers = {
            "Authorization": f"DeepL-Auth-Key {api_key}",
            "Content-Type": "application/json",
        }

        try:
            async with self.http_session.post(
                endpoint,
                json=body,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=10),
            ) as resp:
                raw_body = await resp.text(errors="ignore")
                if resp.status < 200 or resp.status >= 300:
                    print(f"[twitter translate] DeepL HTTP {resp.status} (falling back to Google Translate): {raw_body[:200]}")
                    return None
                data = json.loads(raw_body)
        except Exception as e:
            print(f"[twitter translate] DeepL error for #{tweet.tweet_id}: {type(e).__name__}: {e}")
            return None

        translations = data.get("translations") or []
        if len(translations) != len(keys):
            print(f"[twitter translate] DeepL unexpected response count for #{tweet.tweet_id}")
            return None

        out_main = tweet.text or ""
        out_quote = tweet.quote.text if tweet.quote else ""
        detected_langs: list[str] = []

        for key, item in zip(keys, translations):
            if not isinstance(item, dict):
                return None
            tr_text = str(item.get("text") or "").strip()
            if not tr_text:
                return None
            if key == "main":
                out_main = tr_text
            else:
                out_quote = tr_text
            lang_name = _lang_code_to_name(str(item.get("detected_source_language") or ""))
            if lang_name and lang_name.lower() != "english":
                detected_langs.append(lang_name)

        return {
            "main": out_main,
            "quote": out_quote,
            "source_lang": detected_langs[0] if detected_langs else "",
            "model": "DeepL",
        }

    async def _translate_text_generic(self, text: str) -> tuple[str, str] | None:
        """
        Translates arbitrary text to English via non-LLM machine translation endpoints
        (no content refusals, no API key). Returns (translated_text, source_lang_name) or None.
        """
        if not text.strip():
            return "", ""
        if not self.http_session or self.http_session.closed:
            return None

        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            )
        }

        # Endpoint 1: translate.googleapis.com/translate_a/single
        try:
            async with self.http_session.get(
                "https://translate.googleapis.com/translate_a/single",
                params={
                    "client": "gtx",
                    "sl": "auto",
                    "tl": "en",
                    "dt": "t",
                    "q": text[:4000],
                },
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=10),
            ) as resp:
                if resp.status == 200:
                    data = await resp.json(content_type=None)
                    if isinstance(data, list) and data and isinstance(data[0], list):
                        translated = "".join(
                            seg[0]
                            for seg in data[0]
                            if isinstance(seg, list) and seg and isinstance(seg[0], str)
                        ).strip()
                        lang_code = data[2] if len(data) > 2 and isinstance(data[2], str) else ""
                        if translated:
                            return translated, _lang_code_to_name(lang_code)
                else:
                    print(f"[twitter translate] gtx HTTP {resp.status}")
        except Exception as e:
            print(f"[twitter translate] gtx error: {type(e).__name__}: {e}")

        # Endpoint 2: clients5.google.com/translate_a/t (fallback if gtx 429s/fails)
        try:
            async with self.http_session.get(
                "https://clients5.google.com/translate_a/t",
                params={
                    "client": "dict-chrome-ex",
                    "sl": "auto",
                    "tl": "en",
                    "q": text[:4000],
                },
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=10),
            ) as resp:
                if resp.status == 200:
                    data = await resp.json(content_type=None)
                    translated = ""
                    lang_code = ""
                    if isinstance(data, list) and data:
                        first = data[0]
                        if isinstance(first, list) and first:
                            translated = str(first[0]).strip()
                            if len(first) > 1 and isinstance(first[1], str):
                                lang_code = first[1]
                        elif isinstance(first, str):
                            translated = first.strip()
                    if translated:
                        return translated, _lang_code_to_name(lang_code)
                else:
                    print(f"[twitter translate] clients5 HTTP {resp.status}")
        except Exception as e:
            print(f"[twitter translate] clients5 error: {type(e).__name__}: {e}")

        return None

    async def _translate_tweet_generic(self, tweet: TweetData) -> dict[str, str] | None:
        """Translates main + quote text via generic machine translator (never refuses)."""
        main_needs = bool(tweet.text.strip()) and not _is_part_english_or_empty(tweet.text, tweet.lang)
        quote_needs = (
            tweet.quote is not None
            and bool(tweet.quote.text.strip())
            and not _is_part_english_or_empty(tweet.quote.text, tweet.quote.lang)
        )

        tasks = []
        keys = []
        if main_needs:
            keys.append("main")
            tasks.append(self._translate_text_generic(tweet.text))
        if quote_needs and tweet.quote is not None:
            keys.append("quote")
            tasks.append(self._translate_text_generic(tweet.quote.text))

        if not tasks:
            return {
                "main": tweet.text or "",
                "quote": tweet.quote.text if tweet.quote else "",
                "source_lang": "English",
                "model": "Google Translate",
            }

        results = await asyncio.gather(*tasks)
        out_main = tweet.text or ""
        out_quote = tweet.quote.text if tweet.quote else ""
        detected_langs: list[str] = []

        for key, res in zip(keys, results):
            if res is None:
                return None
            tr_text, tr_lang = res
            if key == "main":
                out_main = tr_text
            else:
                out_quote = tr_text
            if tr_lang and tr_lang.lower() != "english":
                detected_langs.append(tr_lang)

        return {
            "main": out_main,
            "quote": out_quote,
            "source_lang": detected_langs[0] if detected_langs else "",
            "model": "Google Translate",
        }

    async def translate_tweet(self, tweet: TweetData) -> dict[str, str] | None:
        """
        Translation fallback pipeline:
        1) gemini-helium (GEMINI_MODEL)
        2) gemini-3.5-flash-lite (GEMINI_FALLBACK_MODELS)
        3) DeepL API (DEEPL_API_KEY ? Free :fx or Pro auto-detected)
        4) Google Translate (gtx -> clients5, zero key, never refuses)

        Optional TRANSLATOR_MODE override: 'deepl' or 'google' to jump straight to that tier.
        Returns {"main": str, "quote": str, "source_lang": str, "model": str} or None on failure.
        """
        if not _has_translatable_text(tweet):
            return {"main": "", "quote": "", "source_lang": "", "model": ""}

        cached = self._get_cached_translation(tweet.tweet_id)
        if cached is not None:
            return cached

        mode = os.getenv("TRANSLATOR_MODE", "fallback").strip().lower()
        api_key = os.getenv("GEMINI_API_KEY", "").strip()

        # Tiers 1 & 2: Gemini (helium -> flash-lite)
        if mode not in ("openrouter", "deepl", "google") and api_key and self.http_session and not self.http_session.closed:
            primary = os.getenv("GEMINI_MODEL", GEMINI_DEFAULT_MODEL).strip() or GEMINI_DEFAULT_MODEL
            raw_g_fb = os.getenv("GEMINI_FALLBACK_MODELS", "").strip()
            g_fallbacks = [m.strip() for m in raw_g_fb.split(",") if m.strip()] if raw_g_fb else list(GEMINI_FALLBACK_MODELS)
            models_to_try = list(dict.fromkeys([primary, *g_fallbacks]))

            user_payload = {
                "main": tweet.text or "",
                "quote": tweet.quote.text if tweet.quote else "",
            }
            system_prompt = (
                "Translate the provided social media post fields ('main' and 'quote') into natural English. "
                "Preserve tone, slang, emojis, line breaks, @mentions, hashtags, and URLs. "
                "If a field is already in English or empty, return it as-is. "
                "Also include 'source_lang' with the primary non-English language name in English "
                "(e.g. 'Japanese', 'Vietnamese', 'Chinese', 'Korean', 'Spanish'). "
                "If all text is already in English, set 'source_lang' to 'English'. "
                "If unknown (e.g. only emojis/symbols), set 'source_lang' to ''. "
                "Do not add explanations or commentary. "
                "Respond strictly with a JSON object having keys 'main', 'quote', and 'source_lang'."
            )
            body = {
                "systemInstruction": {"parts": [{"text": system_prompt}]},
                "contents": [{"role": "user", "parts": [{"text": json.dumps(user_payload, ensure_ascii=False)}]}],
                "generationConfig": {
                    "thinkingConfig": {"thinkingLevel": "MINIMAL"},
                    "responseMimeType": "application/json",
                },
            }

            for model in models_to_try:
                endpoint = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
                try:
                    async with self.http_session.post(
                        endpoint,
                        json=body,
                        headers={
                            "x-goog-api-key": api_key,
                            "Content-Type": "application/json",
                        },
                        timeout=aiohttp.ClientTimeout(total=12 if model == primary else 15),
                    ) as resp:
                        raw_body = await resp.text(errors="ignore")
                        if resp.status in (404, 429, 500, 502, 503, 504):
                            print(f"[twitter translate] {model} HTTP {resp.status} (trying next fallback): {raw_body[:180]}")
                            continue
                        if resp.status < 200 or resp.status >= 300:
                            print(f"[twitter translate] {model} HTTP {resp.status} (falling back to DeepL): {raw_body[:200]}")
                            break
                        resp_json = json.loads(raw_body)
                except Exception as e:
                    print(f"[twitter translate] {model} request error for #{tweet.tweet_id}: {type(e).__name__}: {e}")
                    continue

                candidates = resp_json.get("candidates") or []
                if not candidates:
                    print(f"[twitter translate] {model} no candidates for #{tweet.tweet_id} (trying next)")
                    continue

                parts = (candidates[0].get("content") or {}).get("parts") or []
                text_out = "".join(
                    part.get("text", "") for part in parts if isinstance(part, dict) and not part.get("thought")
                ).strip()
                if not text_out:
                    reason = candidates[0].get("finishReason", "UNKNOWN")
                    print(f"[twitter translate] {model} refused/empty for #{tweet.tweet_id} (finishReason={reason}), trying next")
                    continue

                text_out = re.sub(r'^```(?:json)?\s*|\s*```$', '', text_out.strip(), flags=re.IGNORECASE)

                try:
                    parsed = json.loads(text_out)
                    result = {
                        "main": str(parsed.get("main") if parsed.get("main") is not None else tweet.text),
                        "quote": str(
                            parsed.get("quote")
                            if parsed.get("quote") is not None
                            else (tweet.quote.text if tweet.quote else "")
                        ),
                        "source_lang": str(parsed.get("source_lang") or "").strip(),
                        "model": model,
                    }
                except Exception as e:
                    print(f"[twitter translate] {model} JSON parse error for #{tweet.tweet_id}: {e}")
                    continue

                self._set_cached_translation(tweet.tweet_id, result)
                return result

        # Tier 3: OpenRouter (env: OPENROUTER_MODELS)
        if mode not in ("deepl", "google"):
            or_result = await self._translate_tweet_openrouter(tweet)
            if or_result is not None:
                print(f"[twitter translate] Used {or_result['model']} for #{tweet.tweet_id}")
                self._set_cached_translation(tweet.tweet_id, or_result)
                return or_result

        # Tier 4: DeepL API
        if mode != "google":
            deepl_result = await self._translate_tweet_deepl(tweet)
            if deepl_result is not None:
                print(f"[twitter translate] Used DeepL for #{tweet.tweet_id}")
                self._set_cached_translation(tweet.tweet_id, deepl_result)
                return deepl_result

        # Tier 5: Google Translate (last-resort, never refuses, no API key)
        generic_result = await self._translate_tweet_generic(tweet)
        if generic_result is not None:
            print(f"[twitter translate] Used Google Translate for #{tweet.tweet_id}")
            self._set_cached_translation(tweet.tweet_id, generic_result)
            return generic_result

        return None


    async def _convert_mp4_to_gif_file(
        self,
        mp4_url: str,
        max_bytes: int,
        filename: str,
        spoiler: bool = False,
        acquire_timeout: float = 60.0,
    ) -> discord.File | None:
        """
        Downloads an X silent GIF MP4 and converts it to a real looping .gif via single-threaded ffmpeg.
        Returns None (triggering .mp4 fallback) if busy, missing ffmpeg, timed out, OOM, or too large.
        """
        if not shutil.which("ffmpeg") or not self.http_session or self.http_session.closed:
            return None

        acquired = False
        try:
            await asyncio.wait_for(_FFMPEG_SEM.acquire(), timeout=acquire_timeout)
            acquired = True
        except asyncio.TimeoutError:
            print("[twitter gif] ffmpeg busy; falling back to MP4 immediately")
            return None

        tmp_dir: str | None = None
        try:
            max_download_bytes = 10 * 1024 * 1024
            try:
                async with self.http_session.get(
                    mp4_url,
                    headers={"User-Agent": TWITTER_API_UA},
                    timeout=aiohttp.ClientTimeout(total=10),
                ) as resp:
                    if resp.status < 200 or resp.status >= 300:
                        return None
                    content_len = resp.headers.get("Content-Length")
                    if content_len and content_len.isdigit() and int(content_len) > max_download_bytes:
                        return None
                    mp4_bytes = await resp.read()
                    if len(mp4_bytes) > max_download_bytes:
                        return None
            except Exception as e:
                print(f"[twitter gif] MP4 download error: {type(e).__name__}: {e}")
                return None

            tmp_dir = tempfile.mkdtemp(prefix="twgif_")
            in_path = os.path.join(tmp_dir, "input.mp4")
            out_path = os.path.join(tmp_dir, "output.gif")
            with open(in_path, "wb") as f:
                f.write(mp4_bytes)

            # Pass 1: fast 400px @ 12fps
            status = await _run_ffmpeg_gif(in_path, out_path, fps=12, max_width=400, max_colors=128, timeout=10.0)
            if status != "ok":
                # Never retry on timeout or OOM (-9)
                return None
            if os.path.getsize(out_path) <= max_bytes:
                with open(out_path, "rb") as f:
                    return discord.File(io.BytesIO(f.read()), filename=filename, spoiler=spoiler)

            # Pass 2: only runs when Pass 1 succeeded cleanly but exceeded max_bytes
            status = await _run_ffmpeg_gif(in_path, out_path, fps=8, max_width=260, max_colors=64, timeout=10.0)
            if status == "ok" and os.path.getsize(out_path) <= max_bytes:
                with open(out_path, "rb") as f:
                    return discord.File(io.BytesIO(f.read()), filename=filename, spoiler=spoiler)

            if status == "ok":
                print(f"[twitter gif] Converted GIF too large ({os.path.getsize(out_path)} > {max_bytes}), falling back to MP4")
            return None
        finally:
            if tmp_dir:
                shutil.rmtree(tmp_dir, ignore_errors=True)
            if acquired:
                _FFMPEG_SEM.release()

    async def _stitch_tweet_images(
        self,
        images: list[TweetMedia],
        max_bytes: int,
        spoiler: bool = False,
    ) -> tuple[discord.File, int] | None:
        """
        Downloads all image URLs concurrently and stitches them left -> right.
        Returns (discord.File, byte_size) or None to fall back to normal gallery.
        """
        if (
            len(images) < 2
            or len(images) > TWITTER_STITCH_MAX_IMAGES
            or not self.http_session
            or self.http_session.closed
        ):
            return None

        max_download_bytes = 20 * 1024 * 1024

        async def _download(url: str) -> bytes | None:
            try:
                async with self.http_session.get(
                    url,
                    headers={"User-Agent": TWITTER_API_UA},
                    timeout=aiohttp.ClientTimeout(total=15),
                ) as resp:
                    if resp.status < 200 or resp.status >= 300:
                        print(f"[twitter merge] HTTP {resp.status} for {url}")
                        return None
                    content_len = resp.headers.get("Content-Length")
                    if content_len and content_len.isdigit() and int(content_len) > max_download_bytes:
                        return None
                    data = await resp.read()
                    return data if len(data) <= max_download_bytes else None
            except Exception as e:
                print(f"[twitter merge] Download error for {url}: {e}")
                return None

        results = await asyncio.gather(*(_download(m.url) for m in images))
        if any(r is None for r in results):
            print("[twitter merge] One or more images failed to download; falling back to normal gallery")
            return None

        raw_images = [r for r in results if r is not None]
        stitched_bytes = await asyncio.to_thread(_stitch_images_sync, raw_images, max_bytes)
        if not stitched_bytes:
            return None

        file = discord.File(io.BytesIO(stitched_bytes), filename="merged.jpg", spoiler=spoiler)
        return file, len(stitched_bytes)

    async def _resolve_media_items(
        self,
        media_slice: list[TweetMedia],
        max_total_bytes: int,
        spoiler: bool,
        prefix: str = "tw",
        reuse_attachments: dict[str, str] | None = None,
        skip_gif_convert: bool = False,
    ) -> tuple[list[discord.MediaGalleryItem], list[discord.File]]:
        """
        Resolves a list of TweetMedia into MediaGalleryItems + optional uploaded GIF Files.
        If reuse_attachments is supplied (when editing an existing message), already-uploaded
        GIFs are reused by filename without re-downloading or re-running ffmpeg.
        """
        gif_indices = [i for i, m in enumerate(media_slice) if m.kind == "gif"]
        reused_gifs: dict[int, str] = {}
        indices_to_convert: list[int] = []

        for i in gif_indices:
            key = f"{prefix}_{i}.gif"
            if reuse_attachments and key in reuse_attachments:
                reused_gifs[i] = reuse_attachments[key]
            else:
                indices_to_convert.append(i)

        per_gif_budget = max_total_bytes // max(len(indices_to_convert), 1)
        gif_results: dict[int, discord.File] = {}

        if reuse_attachments is None and indices_to_convert and not skip_gif_convert:
            tasks = [
                self._convert_mp4_to_gif_file(
                    media_slice[i].url,
                    max_bytes=per_gif_budget,
                    filename=f"{prefix}_{i}.gif",
                    spoiler=spoiler,
                )
                for i in indices_to_convert
            ]
            results = await asyncio.gather(*tasks, return_exceptions=True)
            for idx, res in zip(indices_to_convert, results):
                if isinstance(res, discord.File):
                    gif_results[idx] = res

        gallery_items: list[discord.MediaGalleryItem] = []
        files: list[discord.File] = []

        for i, m in enumerate(media_slice):
            desc = _truncate(m.alt_text, 1024) if m.alt_text else None
            if i in reused_gifs:
                gallery_items.append(
                    discord.MediaGalleryItem(
                        media=f"attachment://{reused_gifs[i]}",
                        description=desc,
                        spoiler=spoiler,
                    )
                )
            elif i in gif_results:
                gif_file = gif_results[i]
                files.append(gif_file)
                gallery_items.append(
                    discord.MediaGalleryItem(
                        media=f"attachment://{gif_file.filename}",
                        description=desc,
                        spoiler=spoiler,
                    )
                )
            else:
                gallery_items.append(
                    discord.MediaGalleryItem(
                        media=m.url,
                        description=desc,
                        spoiler=spoiler,
                    )
                )

        return gallery_items, files

    # ------------------------------------------
    # UNIFIED COMPONENTS V2 LAYOUT BUILDER
    # ------------------------------------------
    async def build_tweet_layout_view(
        self,
        tweet: TweetData,
        page: int = 0,
        qt_page: int = 0,
        spoiler: bool = False,
        guild_filesize_limit: int = 10 * 1024 * 1024,
        mentions: list[str] | None = None,
        existing_mention_line: str | None = None,
        merge_images: bool = False,
        pre_translated: bool = False,
        translation: dict[str, str] | None = None,
        translating_pending: bool = False,
        already_english: bool = False,
        reuse_attachments: dict[str, str] | None = None,
    ) -> tuple[discord.ui.LayoutView, list[discord.File], list[str]]:
        """
        Builds a single unified Components V2 Container for outer tweet + optional quoted tweet
        (both keeping their own PFP SmallThumbnail, MediaGallery, and independent >9 pagination).
        Separator is only inserted when both outer and quoted tweets are text-only.
        Returns (view, files, overflow_mentions).
        """
        max_total_bytes = max(guild_filesize_limit - 256 * 1024, 1024 * 1024)
        quote = tweet.quote

        if quote is not None and quote.media:
            qt_total_media = len(quote.media)
            qt_total_pages = max(1, (qt_total_media + TWITTER_MEDIA_PER_PAGE - 1) // TWITTER_MEDIA_PER_PAGE)
            qt_page = max(0, min(qt_page, qt_total_pages - 1))
            qt_start = qt_page * TWITTER_MEDIA_PER_PAGE
            qt_media_slice = quote.media[qt_start : qt_start + TWITTER_MEDIA_PER_PAGE]
        else:
            qt_total_media = 0
            qt_total_pages = 1
            qt_page = 0
            qt_start = 0
            qt_media_slice = []

        show_translated = pre_translated and translation is not None and not translating_pending
        display_main_text = (translation.get("main") if show_translated else tweet.text) or ""
        display_quote_text = (
            (translation.get("quote") if show_translated else quote.text) if quote is not None else ""
        ) or ""

        # !m horizontal image merge (reuses existing merged.jpg if editing in place)
        merged_item: discord.MediaGalleryItem | None = None
        merged_files: list[discord.File] = []
        merged_count = 0
        remaining_bytes = max_total_bytes

        image_media = [m for m in tweet.media if m.kind == "image"]
        non_image_media = [m for m in tweet.media if m.kind != "image"]

        if merge_images and len(image_media) >= 2:
            if reuse_attachments is not None and "merged.jpg" in reuse_attachments:
                merged_count = len(image_media)
                merged_item = discord.MediaGalleryItem(
                    media=f"attachment://{reuse_attachments['merged.jpg']}",
                    description=f"Merged {merged_count} images",
                    spoiler=spoiler,
                )
            elif reuse_attachments is None:
                has_any_gif = any(m.kind == "gif" for m in non_image_media) or any(
                    m.kind == "gif" for m in qt_media_slice
                )
                stitch_budget = int(max_total_bytes * 0.7) if has_any_gif else max_total_bytes
                stitch_result = await self._stitch_tweet_images(
                    image_media, max_bytes=max(stitch_budget, 256 * 1024), spoiler=spoiler
                )
                if stitch_result is not None:
                    merged_file, merged_size = stitch_result
                    merged_files.append(merged_file)
                    merged_count = len(image_media)
                    remaining_bytes = max(max_total_bytes - merged_size, 256 * 1024)
                    merged_item = discord.MediaGalleryItem(
                        media=f"attachment://{merged_file.filename}",
                        description=f"Merged {merged_count} images",
                        spoiler=spoiler,
                    )

        # Build paginated list for outer tweet
        if merged_item is not None:
            total_slots = 1 + len(non_image_media)
            total_pages = max(1, (total_slots + TWITTER_MEDIA_PER_PAGE - 1) // TWITTER_MEDIA_PER_PAGE)
            page = max(0, min(page, total_pages - 1))
            start = page * TWITTER_MEDIA_PER_PAGE
            end = start + TWITTER_MEDIA_PER_PAGE
            include_merged_on_page = start == 0
            page_media = non_image_media[max(0, start - 1) : max(0, end - 1)]
        else:
            total_slots = len(tweet.media)
            total_pages = max(1, (total_slots + TWITTER_MEDIA_PER_PAGE - 1) // TWITTER_MEDIA_PER_PAGE)
            page = max(0, min(page, total_pages - 1))
            start = page * TWITTER_MEDIA_PER_PAGE
            include_merged_on_page = False
            page_media = tweet.media[start : start + TWITTER_MEDIA_PER_PAGE]

        # Reserve remaining upload budget across outer + QT GIF conversions
        outer_gif_count = sum(1 for m in page_media if m.kind == "gif")
        qt_gif_count = sum(1 for m in qt_media_slice if m.kind == "gif")
        total_gif_slots = outer_gif_count + qt_gif_count
        skip_gif_convert = True

        outer_bytes = (
            int(remaining_bytes * (outer_gif_count / total_gif_slots))
            if total_gif_slots > 0
            else remaining_bytes
        )
        qt_bytes = remaining_bytes - outer_bytes if total_gif_slots > 0 else remaining_bytes

        outer_items, outer_files = await self._resolve_media_items(
            page_media,
            max_total_bytes=max(outer_bytes, 256 * 1024),
            spoiler=spoiler,
            prefix=f"tw{page}",
            reuse_attachments=reuse_attachments,
            skip_gif_convert=skip_gif_convert,
        )
        if include_merged_on_page and merged_item is not None:
            outer_items = [merged_item, *outer_items]
            outer_files = [*merged_files, *outer_files]

        qt_items: list[discord.MediaGalleryItem] = []
        qt_files: list[discord.File] = []
        if qt_media_slice:
            qt_items, qt_files = await self._resolve_media_items(
                qt_media_slice,
                max_total_bytes=max(qt_bytes, 256 * 1024),
                spoiler=spoiler,
                prefix=f"qt{qt_page}",
                reuse_attachments=reuse_attachments,
                skip_gif_convert=skip_gif_convert,
            )

        all_files = outer_files + qt_files
        budget = _V2_MAX_TEXT_BUDGET

        def _take(text: str, max_single: int) -> str:
            nonlocal budget
            clipped = _truncate(text, min(max_single, budget))
            budget -= len(clipped)
            return clipped

        view = discord.ui.LayoutView(timeout=None)
        container = discord.ui.Container()

        # ---- Outer tweet ----
        clean_author = tweet.author_name.replace("\n", " ").replace("\r", " ").strip()
        header_txt = _take(
            f"**{clean_author}** • [@{tweet.author_handle}](https://x.com/{tweet.author_handle})",
            300,
        )
        header_displays: list[discord.ui.TextDisplay] = [discord.ui.TextDisplay(header_txt)]
        if display_main_text:
            main_for_card = (
                "\n".join(f"### {line}" if line.strip() else "" for line in display_main_text.splitlines())
                if quote is not None
                else display_main_text
            )
            body_txt = _take(main_for_card, 1800)
            if body_txt:
                header_displays.append(discord.ui.TextDisplay(body_txt))

        if tweet.author_avatar:
            outer_thumb = (
                discord.ui.Thumbnail(
                    media=tweet.author_avatar,
                    description=f"@{tweet.author_handle}",
                    spoiler=False,
                )
                if quote is not None
                else SmallThumbnail(
                    media=tweet.author_avatar,
                    description=f"@{tweet.author_handle}",
                    spoiler=False,
                )
            )
            container.add_item(
                discord.ui.Section(
                    *header_displays,
                    accessory=outer_thumb,
                )
            )
        else:
            for d in header_displays:
                container.add_item(d)

        if outer_items:
            container.add_item(discord.ui.MediaGallery(*outer_items))

        # ActionRow: Outer pagination (if >1 page) + Translating.../Original/Translate button
        spoiler_flag = "1" if spoiler else "0"
        merge_flag = "1" if merged_count > 0 else "0"
        en_flag = "1" if (show_translated or translating_pending or already_english) else "0"

        if total_pages > 1:
            container.add_item(
                discord.ui.ActionRow(
                    discord.ui.Button(
                        label="\u25c0",
                        style=discord.ButtonStyle.secondary,
                        custom_id=f"twpg:{tweet.tweet_id}:{page - 1}:{spoiler_flag}:{merge_flag}:{en_flag}:{qt_page}",
                        disabled=(page <= 0),
                    ),
                    discord.ui.Button(
                        label=f"{page + 1}/{total_pages}",
                        style=discord.ButtonStyle.secondary,
                        custom_id=f"twpginfo:{tweet.tweet_id}",
                        disabled=True,
                    ),
                    discord.ui.Button(
                        label="\u25b6",
                        style=discord.ButtonStyle.secondary,
                        custom_id=f"twpg:{tweet.tweet_id}:{page + 1}:{spoiler_flag}:{merge_flag}:{en_flag}:{qt_page}",
                        disabled=(page >= total_pages - 1),
                    ),
                )
            )

        translate_btn: discord.ui.Button | None = None
        if _has_translatable_text(tweet) and not already_english:
            if translating_pending:
                translate_btn = discord.ui.Button(
                    label="Translating...",
                    emoji="\u23f3",
                    style=discord.ButtonStyle.secondary,
                    custom_id=f"twtrpending:{tweet.tweet_id}",
                    disabled=True,
                )
            elif show_translated:
                translate_btn = discord.ui.Button(
                    label="Original",
                    emoji="\U0001f4dd",
                    style=discord.ButtonStyle.secondary,
                    custom_id=f"twtr:{tweet.tweet_id}:orig",
                )
            else:
                translate_btn = discord.ui.Button(
                    label="Translate",
                    emoji="\U0001f310",
                    style=discord.ButtonStyle.secondary,
                    custom_id=f"twtr:{tweet.tweet_id}:en",
                )

        # ---- Quoted tweet (unified inside the same container, separator only if both are text-only) ----
        if quote is not None:
            clean_qt_author = quote.author_name.replace("\n", " ").replace("\r", " ").strip()
            qt_header_line = (
                f"> [Quoting](<{quote.url}>) **{clean_qt_author}** "
                f"([@{quote.author_handle}](https://x.com/{quote.author_handle}))"
            )
            qt_body_raw = display_quote_text if quote.media else (display_quote_text or "*[No text]*")
            if qt_body_raw:
                quoted_lines = "\n".join(
                    f"> {line}" if line.strip() else "> \u200b"
                    for line in qt_body_raw.splitlines()
                )
                qt_combined = _take(f"{qt_header_line}\n{quoted_lines}", 1150)
            else:
                qt_combined = _take(qt_header_line, 260)

            qt_displays: list[discord.ui.TextDisplay] = [discord.ui.TextDisplay(qt_combined)]
            if quote.author_avatar:
                container.add_item(
                    discord.ui.Section(
                        *qt_displays,
                        accessory=SmallThumbnail(
                            media=quote.author_avatar,
                            description=f"@{quote.author_handle}",
                            spoiler=False,
                        ),
                    )
                )
            else:
                for d in qt_displays:
                    container.add_item(d)

            if qt_items:
                container.add_item(discord.ui.MediaGallery(*qt_items))

            if qt_total_pages > 1:
                container.add_item(
                    discord.ui.ActionRow(
                        discord.ui.Button(
                            label="◀",
                            style=discord.ButtonStyle.secondary,
                            custom_id=f"twqpg:{tweet.tweet_id}:{page}:{spoiler_flag}:{merge_flag}:{en_flag}:{qt_page - 1}",
                            disabled=(qt_page <= 0),
                        ),
                        discord.ui.Button(
                            label=f"{qt_page + 1}/{qt_total_pages}",
                            style=discord.ButtonStyle.secondary,
                            custom_id=f"twqpginfo:{tweet.tweet_id}",
                            disabled=True,
                        ),
                        discord.ui.Button(
                            label="▶",
                            style=discord.ButtonStyle.secondary,
                            custom_id=f"twqpg:{tweet.tweet_id}:{page}:{spoiler_flag}:{merge_flag}:{en_flag}:{qt_page + 1}",
                            disabled=(qt_page >= qt_total_pages - 1),
                        ),
                    )
                )
                qt_end = qt_start + len(qt_items)
                container.add_item(
                    discord.ui.TextDisplay(
                        _take(
                            f"-# [X](<{quote.url}>) • Media {qt_start + 1}–{qt_end} of {qt_total_media}",
                            180,
                        )
                    )
                )

            if quote.nested_quote_url:
                container.add_item(
                    discord.ui.TextDisplay(_take(f"-# ↪ [Quoted post](<{quote.nested_quote_url}>)", 180))
                )
        elif tweet.nested_quote_url:
            container.add_item(
                discord.ui.TextDisplay(_take(f"-# ↪ [Quoted post](<{tweet.nested_quote_url}>)", 180))
            )

        # ---- Footer ----
        footer_parts: list[str] = [f"[X](<{tweet.url}>)"]
        if already_english:
            footer_parts.append("Already in English")
        elif show_translated:
            source_lang = (translation.get("source_lang") or "").strip() if translation else ""
            used_model = (translation.get("model") or "").strip() if translation else ""
            if source_lang and source_lang.lower() != "english":
                label = f"Translated from {source_lang}"
            else:
                label = "Translated"
            if used_model:
                label += f" with {used_model}"
            footer_parts.append(label)
        if merged_count > 0:
            footer_parts.append(f"Merged {merged_count} images")
        if total_pages > 1:
            end_slot = start + len(outer_items)
            footer_parts.append(f"Media {start + 1}–{end_slot} of {total_slots}")
        if tweet.date_epoch:
            footer_parts.append(f"<t:{tweet.date_epoch}:R>")
        footer_txt = _take("-# " + " \u2022 ".join(footer_parts), 200)
        if footer_txt and translate_btn is not None:
            container.add_item(
                discord.ui.Section(
                    discord.ui.TextDisplay(footer_txt),
                    accessory=translate_btn,
                )
            )
        elif footer_txt:
            container.add_item(discord.ui.TextDisplay(footer_txt))
        elif translate_btn is not None:
            container.add_item(discord.ui.ActionRow(translate_btn))

        view.add_item(container)

        # Fused !t mention line (outside container, same single message)
        overflow_mentions: list[str] = []
        if existing_mention_line:
            kept = _truncate(existing_mention_line, budget)
            if kept.startswith("-# ||") and kept.endswith("||"):
                view.add_item(discord.ui.TextDisplay(kept))
        elif mentions:
            prefix = "-# ||"
            suffix = "||"
            inline_batch: list[str] = []
            idx = 0
            while idx < len(mentions) and len(inline_batch) < 70:
                trial = " ".join([*inline_batch, mentions[idx]])
                if len(prefix) + len(trial) + len(suffix) <= budget:
                    inline_batch.append(mentions[idx])
                    idx += 1
                else:
                    break
            if inline_batch:
                view.add_item(discord.ui.TextDisplay(f"{prefix}{' '.join(inline_batch)}{suffix}"))
            overflow_mentions = mentions[idx:]

        return view, all_files, overflow_mentions

    # ------------------------------------------
    # BACKGROUND !en TRANSLATION EDIT
    # ------------------------------------------
    def _collect_page_gif_jobs(
        self,
        tweet: TweetData,
        page: int,
        qt_page: int,
        merge_images: bool,
    ) -> list[tuple[str, int, str]]:
        """
        Returns [(prefix, index_in_slice, mp4_url), ...] for every GIF currently visible
        on (page, qt_page), matching the exact filenames _resolve_media_items expects.
        """
        image_media = [m for m in tweet.media if m.kind == "image"]
        non_image_media = [m for m in tweet.media if m.kind != "image"]

        if merge_images and len(image_media) >= 2:
            total_slots = 1 + len(non_image_media)
            total_pages = max(1, (total_slots + TWITTER_MEDIA_PER_PAGE - 1) // TWITTER_MEDIA_PER_PAGE)
            page = max(0, min(page, total_pages - 1))
            start = page * TWITTER_MEDIA_PER_PAGE
            end = start + TWITTER_MEDIA_PER_PAGE
            page_media = non_image_media[max(0, start - 1) : max(0, end - 1)]
        else:
            total_slots = len(tweet.media)
            total_pages = max(1, (total_slots + TWITTER_MEDIA_PER_PAGE - 1) // TWITTER_MEDIA_PER_PAGE)
            page = max(0, min(page, total_pages - 1))
            start = page * TWITTER_MEDIA_PER_PAGE
            page_media = tweet.media[start : start + TWITTER_MEDIA_PER_PAGE]

        jobs: list[tuple[str, int, str]] = []
        for i, m in enumerate(page_media):
            if m.kind == "gif":
                jobs.append((f"tw{page}", i, m.url))

        quote = tweet.quote
        if quote is not None and quote.media:
            qt_total_pages = max(1, (len(quote.media) + TWITTER_MEDIA_PER_PAGE - 1) // TWITTER_MEDIA_PER_PAGE)
            qt_page = max(0, min(qt_page, qt_total_pages - 1))
            qt_start = qt_page * TWITTER_MEDIA_PER_PAGE
            qt_slice = quote.media[qt_start : qt_start + TWITTER_MEDIA_PER_PAGE]
            for i, m in enumerate(qt_slice):
                if m.kind == "gif":
                    jobs.append((f"qt{qt_page}", i, m.url))

        return jobs

    def _schedule_progressive_gifs(
        self,
        channel: discord.abc.Messageable,
        msg_id: int,
        tweet_data: TweetData,
        page: int,
        qt_page: int,
        spoiler: bool,
        guild_limit: int,
        merge_mode: bool,
        pre_translated: bool,
    ):
        """Starts (or replaces) the background one-by-one GIF converter for a message/page."""
        jobs = self._collect_page_gif_jobs(tweet_data, page, qt_page, merge_mode)
        gen = _GIF_ROLL_GEN.get(msg_id, 0) + 1
        _GIF_ROLL_GEN[msg_id] = gen
        if not jobs or not shutil.which("ffmpeg"):
            return
        asyncio.create_task(
            self._progressive_convert_gifs(
                channel=channel,
                msg_id=msg_id,
                gen=gen,
                jobs=jobs,
                tweet_data=tweet_data,
                page=page,
                qt_page=qt_page,
                spoiler=spoiler,
                guild_limit=guild_limit,
                merge_mode=merge_mode,
                pre_translated=pre_translated,
            )
        )

    async def _progressive_convert_gifs(
        self,
        channel: discord.abc.Messageable,
        msg_id: int,
        gen: int,
        jobs: list[tuple[str, int, str]],
        tweet_data: TweetData,
        page: int,
        qt_page: int,
        spoiler: bool,
        guild_limit: int,
        merge_mode: bool,
        pre_translated: bool,
    ):
        """
        Converts GIFs strictly one at a time, accumulating converted GIF bytes so every
        previously converted GIF stays an autoplaying GIF as each new one finishes.
        """
        max_total_bytes = max(guild_limit - 256 * 1024, 1024 * 1024)
        lock = _GIF_EDIT_LOCKS.setdefault(msg_id, asyncio.Lock())
        uploaded_bytes: dict[str, bytes] = {}
        try:
            for job_idx, (prefix, media_idx, mp4_url) in enumerate(jobs):
                if _GIF_ROLL_GEN.get(msg_id) != gen:
                    return

                try:
                    check_msg = await channel.fetch_message(msg_id)
                except (discord.NotFound, discord.HTTPException):
                    return

                cur_page, cur_qt_page = _extract_current_pages(check_msg)
                if (cur_page, cur_qt_page) != (page, qt_page):
                    return

                base_name = f"{prefix}_{media_idx}.gif"
                if base_name in uploaded_bytes:
                    continue

                other_atts = [
                    att
                    for att in (check_msg.attachments or [])
                    if att.filename.removeprefix("SPOILER_") not in uploaded_bytes
                ]
                if len(other_atts) + len(uploaded_bytes) >= 10:
                    return

                used_bytes = sum(len(b) for b in uploaded_bytes.values()) + sum(
                    att.size for att in other_atts
                )
                remaining_bytes = max_total_bytes - used_bytes
                remaining_jobs = max(1, len(jobs) - job_idx)
                if remaining_bytes < 128 * 1024:
                    print(f"[twitter gif] Out of upload budget on msg {msg_id}; leaving rest as MP4")
                    return

                per_gif_budget = min(remaining_bytes // remaining_jobs, 3 * 1024 * 1024)
                gif_file = await self._convert_mp4_to_gif_file(
                    mp4_url,
                    max_bytes=max(per_gif_budget, 128 * 1024),
                    filename=base_name,
                    spoiler=spoiler,
                    acquire_timeout=60.0,
                )
                if gif_file is None:
                    continue

                # Read bytes once so we can keep re-attaching this GIF on later edits
                gif_file.fp.seek(0)
                raw_gif_bytes = gif_file.fp.read()
                uploaded_bytes[base_name] = raw_gif_bytes

                if _GIF_ROLL_GEN.get(msg_id) != gen:
                    return

                async with lock:
                    try:
                        fresh_msg = await channel.fetch_message(msg_id)
                    except (discord.NotFound, discord.HTTPException):
                        return

                    cur_page, cur_qt_page = _extract_current_pages(fresh_msg)
                    if (cur_page, cur_qt_page) != (page, qt_page) or _GIF_ROLL_GEN.get(msg_id) != gen:
                        return

                    other_atts = [
                        att
                        for att in (fresh_msg.attachments or [])
                        if att.filename.removeprefix("SPOILER_") not in uploaded_bytes
                    ]
                    if len(other_atts) + len(uploaded_bytes) > 10:
                        return

                    reuse_map = _build_reuse_attachment_map(fresh_msg)
                    files_to_send: list[discord.File] = []
                    for g_name, g_bytes in uploaded_bytes.items():
                        gf = discord.File(io.BytesIO(g_bytes), filename=g_name, spoiler=spoiler)
                        reuse_map[g_name] = gf.filename
                        files_to_send.append(gf)

                    is_pending = msg_id in self._pending_translation_msg_ids
                    already_en = pre_translated and _has_translatable_text(tweet_data) and _is_tweet_fully_english(tweet_data)
                    tr = (
                        self._get_cached_translation(tweet_data.tweet_id)
                        if (pre_translated and not is_pending and not already_en)
                        else None
                    )
                    existing_mention_line = _extract_existing_mention_line(fresh_msg)

                    new_view, _, _ = await self.build_tweet_layout_view(
                        tweet=tweet_data,
                        page=page,
                        qt_page=qt_page,
                        spoiler=spoiler,
                        guild_filesize_limit=guild_limit,
                        existing_mention_line=existing_mention_line,
                        merge_images=merge_mode,
                        pre_translated=(tr is not None),
                        translation=tr,
                        translating_pending=is_pending,
                        already_english=already_en,
                        reuse_attachments=reuse_map,
                    )
                    try:
                        await fresh_msg.edit(
                            view=new_view,
                            attachments=[*other_atts, *files_to_send],
                            allowed_mentions=discord.AllowedMentions.none(),
                        )
                    except discord.HTTPException as e:
                        print(f"[twitter gif] Edit failed for msg {msg_id} ({base_name}): HTTP {e.status}: {e}")
                        uploaded_bytes.pop(base_name, None)
                        continue

                if job_idx + 1 < len(jobs):
                    await asyncio.sleep(1.0)
        except Exception as e:
            print(f"[twitter gif] Slow-roll error on msg {msg_id}: {type(e).__name__}: {e}")
        finally:
            uploaded_bytes.clear()
            if _GIF_ROLL_GEN.get(msg_id) == gen:
                _GIF_ROLL_GEN.pop(msg_id, None)
                _GIF_EDIT_LOCKS.pop(msg_id, None)


    def _record_twitter_reply(
        self,
        orig_msg_id: int,
        reply_msg_id: int,
        channel_id: int,
        tweet_id: str,
        spoiler: bool,
        merge_mode: bool,
        pre_translated: bool,
        guild_limit: int,
    ):
        if len(_TWITTER_REPLY_MAP) >= _TWITTER_REPLY_MAP_MAX:
            _TWITTER_REPLY_MAP.pop(next(iter(_TWITTER_REPLY_MAP)), None)
        _TWITTER_REPLY_MAP[orig_msg_id] = {
            "reply_id": reply_msg_id,
            "channel_id": channel_id,
            "tweet_id": tweet_id,
            "spoiler": spoiler,
            "merge": merge_mode,
            "pre_translated": pre_translated,
            "guild_limit": guild_limit,
        }

    async def handle_original_tweet_message_edit(self, orig_msg_id: int, new_content: str):
        """
        Applies !en / !m edits made on a user's already-sent tweet (or Gelbooru->tweet) message
        by editing Relay's existing Components V2 reply in place.
        """
        entry = _TWITTER_REPLY_MAP.get(orig_msg_id)
        if not entry:
            return

        want_merge = bool(re.search(r'(?:^|\s)!m(?:\s|$)', new_content, re.IGNORECASE))
        want_en = bool(re.search(r'(?:^|\s)!en(?:\s|$)', new_content, re.IGNORECASE))

        merge_changed = want_merge != entry["merge"]
        en_changed = want_en != entry["pre_translated"]
        if not merge_changed and not en_changed:
            return

        reply_id = entry["reply_id"]
        channel_id = entry["channel_id"]
        tweet_id = entry["tweet_id"]
        spoiler = entry["spoiler"]
        guild_limit = entry["guild_limit"]

        entry["merge"] = want_merge
        entry["pre_translated"] = want_en

        tweet_data = await self.fetch_tweet(tweet_id)
        if tweet_data is None:
            return

        # Cancel any stale GIF slow-roll if merge layout changed
        if merge_changed:
            _GIF_ROLL_GEN[reply_id] = _GIF_ROLL_GEN.get(reply_id, 0) + 1

        needs_translation = want_en and _has_translatable_text(tweet_data)
        already_english = needs_translation and _is_tweet_fully_english(tweet_data)
        needs_gemini = needs_translation and not already_english
        cached_tr = self._get_cached_translation(tweet_id) if needs_gemini else None
        pending_now = needs_gemini and cached_tr is None

        channel = self._get_messageable(channel_id)
        lock = _GIF_EDIT_LOCKS.setdefault(reply_id, asyncio.Lock())
        async with lock:
            try:
                reply_msg = await channel.fetch_message(reply_id)
            except (discord.NotFound, discord.HTTPException):
                _TWITTER_REPLY_MAP.pop(orig_msg_id, None)
                return

            cur_page, cur_qt_page = _extract_current_pages(reply_msg)
            target_page = 0 if merge_changed else cur_page
            existing_mention_line = _extract_existing_mention_line(reply_msg)
            reuse_map = None if merge_changed else _build_reuse_attachment_map(reply_msg)

            new_view, new_files, _ = await self.build_tweet_layout_view(
                tweet=tweet_data,
                page=target_page,
                qt_page=cur_qt_page,
                spoiler=spoiler,
                guild_filesize_limit=guild_limit,
                existing_mention_line=existing_mention_line,
                merge_images=want_merge,
                pre_translated=(cached_tr is not None),
                translation=cached_tr,
                translating_pending=pending_now,
                already_english=already_english,
                reuse_attachments=reuse_map,
            )

            try:
                if merge_changed:
                    await reply_msg.edit(
                        view=new_view,
                        attachments=new_files,
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
                else:
                    await reply_msg.edit(
                        view=new_view,
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
            except discord.HTTPException as e:
                print(f"[twitter edit] Failed to edit reply {reply_id} for orig {orig_msg_id}: HTTP {e.status}: {e}")
                return

        if merge_changed:
            self._schedule_progressive_gifs(
                channel=channel,
                msg_id=reply_id,
                tweet_data=tweet_data,
                page=target_page,
                qt_page=cur_qt_page,
                spoiler=spoiler,
                guild_limit=guild_limit,
                merge_mode=want_merge,
                pre_translated=want_en,
            )

        if pending_now:
            asyncio.create_task(
                self._finish_pre_translation(
                    sent_msg=reply_msg,
                    tweet_data=tweet_data,
                    spoiler=spoiler,
                    guild_limit=guild_limit,
                    merge_mode=want_merge,
                )
            )
        elif not want_en:
            self._pending_translation_msg_ids.discard(reply_id)

        print(f"[twitter edit] Applied edits on reply {reply_id} (orig={orig_msg_id}, !m={want_merge}, !en={want_en})")

    async def _finish_pre_translation(
        self,
        sent_msg: Message,
        tweet_data: TweetData,
        spoiler: bool,
        guild_limit: int,
        merge_mode: bool,
    ):
        """Translates in the background and edits the already-sent !en message in place."""
        self._pending_translation_msg_ids.add(sent_msg.id)
        try:
            translation = await self.translate_tweet(tweet_data)
            try:
                fresh_msg = await sent_msg.channel.fetch_message(sent_msg.id)
            except (discord.NotFound, discord.HTTPException):
                return

            current_page, current_qt_page = _extract_current_pages(fresh_msg)
            existing_mention_line = _extract_existing_mention_line(fresh_msg)
            reuse_attachments = _build_reuse_attachment_map(fresh_msg)

            new_view, _, _ = await self.build_tweet_layout_view(
                tweet=tweet_data,
                page=current_page,
                qt_page=current_qt_page,
                spoiler=spoiler,
                guild_filesize_limit=guild_limit,
                existing_mention_line=existing_mention_line,
                merge_images=merge_mode,
                pre_translated=(translation is not None),
                translation=translation,
                translating_pending=False,
                reuse_attachments=reuse_attachments,
            )
            lock = _GIF_EDIT_LOCKS.setdefault(sent_msg.id, asyncio.Lock())
            async with lock:
                await fresh_msg.edit(
                    view=new_view,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
        except discord.HTTPException as e:
            print(f"[twitter translate] Failed to edit !en message {sent_msg.id}: HTTP {e.status}: {e}")
        except Exception as e:
            print(f"[twitter translate] Unexpected !en edit error for {sent_msg.id}: {type(e).__name__}: {e}")
        finally:
            self._pending_translation_msg_ids.discard(sent_msg.id)

    # ------------------------------------------
    # MESSAGE & INTERACTION HANDLERS
    # ------------------------------------------
    async def handle_single_twitter_message(self, message: Message, is_test: bool = False):
        """
        Replaces Keto for single raw twitter.com / x.com / cunnyx.com status links:
        - Fetches JSON via vxtwitter -> fxtwitter fallback
        - Supports !m (horizontal stitch) and !en (posts immediately with 'Translating...', skips Gemini if already English)
        - Falls back to KV archive if deleted/unavailable, or fixvx.com on HTTP send error
        """
        link_matches = extract_link_matches(message.content)
        if len(link_matches) != 1:
            return

        raw_url, url_match = link_matches[0]
        m = RAW_TWEET_URL_RE.search(raw_url)
        if not m:
            return

        tweet_id = m.group(2)
        has_blur_role = any(r.id == BLUR_ROLE_ID for r in message.role_mentions) or has_blur_emoji(message.content) or is_problem_child(message.author)
        spoiler = has_blur_role or _is_link_spoilered(message.content, url_match)
        merge_mode = bool(re.search(r'(?:^|\s)!m(?:\s|$)', message.content, re.IGNORECASE))
        pre_translate = bool(re.search(r'(?:^|\s)!en(?:\s|$)', message.content, re.IGNORECASE))

        allowed = (
            discord.AllowedMentions.none()
            if is_test
            else discord.AllowedMentions(users=True, roles=False, everyone=False)
        )

        async def _get_pings():
            async with self.action_lock:
                return await self._get_emoji_tag_members_ref(message, include_author=is_test)

        guild_limit = getattr(message.guild, "filesize_limit", 10 * 1024 * 1024)

        async with message.channel.typing():
            tweet_data, members_to_ping = await asyncio.gather(
                self.fetch_tweet(tweet_id),
                _get_pings(),
            )
            mentions = [mem.mention for mem in members_to_ping]

            if tweet_data is not None:
                needs_translation = pre_translate and _has_translatable_text(tweet_data)
                already_english = needs_translation and _is_tweet_fully_english(tweet_data)
                needs_gemini = needs_translation and not already_english
                cached_translation = self._get_cached_translation(tweet_id) if needs_gemini else None
                pending_now = needs_gemini and cached_translation is None

                view, files, overflow_mentions = await self.build_tweet_layout_view(
                    tweet=tweet_data,
                    page=0,
                    spoiler=spoiler,
                    guild_filesize_limit=guild_limit,
                    mentions=mentions,
                    merge_images=merge_mode,
                    pre_translated=(cached_translation is not None),
                    translation=cached_translation,
                    translating_pending=pending_now,
                    already_english=already_english,
                )

                try:
                    sent_msg = await message.reply(
                        view=view,
                        files=files if files else discord.utils.MISSING,
                        allowed_mentions=allowed,
                        mention_author=False,
                        silent=is_test,
                    )
                    for i in range(0, len(overflow_mentions), 70):
                        chunk = f"-# ||{' '.join(overflow_mentions[i : i + 70])}||"
                        await message.reply(
                            content=chunk,
                            allowed_mentions=allowed,
                            mention_author=False,
                            silent=is_test,
                        )
                    self._issue_suppression_token(message, source="relay", reply_id=sent_msg.id)
                    self._record_twitter_reply(
                        orig_msg_id=message.id,
                        reply_msg_id=sent_msg.id,
                        channel_id=sent_msg.channel.id,
                        tweet_id=tweet_id,
                        spoiler=spoiler,
                        merge_mode=merge_mode,
                        pre_translated=pre_translate,
                        guild_limit=guild_limit,
                    )
                    self._schedule_progressive_gifs(
                        channel=sent_msg.channel,
                        msg_id=sent_msg.id,
                        tweet_data=tweet_data,
                        page=0,
                        qt_page=0,
                        spoiler=spoiler,
                        guild_limit=guild_limit,
                        merge_mode=merge_mode,
                        pre_translated=pre_translate,
                    )
                    if not is_test and message.guild and message.guild.id == ARCHIVE_PRUNE_GUILD_ID:
                        asyncio.create_task(self._delete_archived_tweet(tweet_id, message.guild.id))
                    if pending_now:
                        asyncio.create_task(
                            self._finish_pre_translation(
                                sent_msg=sent_msg,
                                tweet_data=tweet_data,
                                spoiler=spoiler,
                                guild_limit=guild_limit,
                                merge_mode=merge_mode,
                            )
                        )
                    return
                except discord.HTTPException as e:
                    print(f"[twitter] Components V2 send failed for #{tweet_id}: HTTP {e.status}: {e}")

        # Fallback 1: KV dead-tweet archive
        archive_url = await self._get_archived_tweet_url(tweet_id)
        if archive_url:
            display_url = f"{format_masked_link(1, archive_url, spoiler=spoiler)} (Archived)"
            chunks = build_batch_reply_chunks([display_url], mentions, line_prefix="-# ")
            first_reply_id: int | None = None
            for chunk in chunks:
                sent = await message.reply(
                    content=chunk,
                    allowed_mentions=allowed,
                    mention_author=False,
                    silent=is_test,
                )
                if first_reply_id is None:
                    first_reply_id = sent.id
            print(
                f"[tweet archive][KEEP] Posted archive fallback {archive_url} "
                f"for dead tweet #{tweet_id} (saved copy kept for 90-day TTL)"
            )
            self._issue_suppression_token(message, source="relay", reply_id=first_reply_id)
            return

        # Fallback 2: fixvx.com masked link so the tweet still has a chance to embed
        fixed_url = fix_social_links(raw_url)
        display_url = format_masked_link(1, fixed_url, spoiler=spoiler)
        chunks = build_batch_reply_chunks([display_url], mentions, line_prefix="-# ")
        first_reply_id = None
        for chunk in chunks:
            sent = await message.reply(
                content=chunk,
                allowed_mentions=allowed,
                mention_author=False,
                silent=is_test,
            )
            if first_reply_id is None:
                first_reply_id = sent.id
            self._schedule_dead_tweet_check(sent, is_test=is_test)
        self._issue_suppression_token(message, source="relay", reply_id=first_reply_id)

    async def handle_twitter_page_interaction(self, interaction: discord.Interaction):
        """Stateless handler for twpg:/twqpg:<tweet_id>:<page>:<spoiler>:<merge>:<en>:<qt_page> buttons."""
        custom_id = (interaction.data or {}).get("custom_id", "")
        parts = custom_id.split(":")
        if len(parts) not in (4, 5, 6, 7):
            return

        _, tweet_id, page_str, spoiler_flag = parts[:4]
        merge_images = parts[4] == "1" if len(parts) >= 5 else False
        pre_translated = parts[5] == "1" if len(parts) >= 6 else False
        try:
            page = int(page_str)
            qt_page = int(parts[6]) if len(parts) >= 7 else 0
        except ValueError:
            return
        spoiler = spoiler_flag == "1"

        await interaction.response.defer()

        tweet_data = await self.fetch_tweet(tweet_id)
        if tweet_data is None:
            await interaction.followup.send(
                "❌ Could not reload this tweet (it may have been deleted).",
                ephemeral=True,
            )
            return

        msg_id = interaction.message.id if interaction.message else 0
        is_pending = msg_id in self._pending_translation_msg_ids
        already_english = (
            pre_translated
            and _has_translatable_text(tweet_data)
            and _is_tweet_fully_english(tweet_data)
        )
        translation: dict[str, str] | None = None
        if pre_translated and not is_pending and not already_english and _has_translatable_text(tweet_data):
            translation = self._get_cached_translation(tweet_id) or await self.translate_tweet(tweet_data)

        guild_limit = getattr(interaction.guild, "filesize_limit", 10 * 1024 * 1024)
        existing_mention_line = _extract_existing_mention_line(interaction.message)

        view, files, _ = await self.build_tweet_layout_view(
            tweet=tweet_data,
            page=page,
            qt_page=qt_page,
            spoiler=spoiler,
            guild_filesize_limit=guild_limit,
            existing_mention_line=existing_mention_line,
            merge_images=merge_images,
            pre_translated=(pre_translated and translation is not None),
            translation=translation,
            translating_pending=is_pending,
            already_english=already_english,
        )

        try:
            await interaction.edit_original_response(
                view=view,
                attachments=files,
            )
            if interaction.message is not None:
                self._schedule_progressive_gifs(
                    channel=interaction.message.channel,
                    msg_id=interaction.message.id,
                    tweet_data=tweet_data,
                    page=page,
                    qt_page=qt_page,
                    spoiler=spoiler,
                    guild_limit=guild_limit,
                    merge_mode=merge_images,
                    pre_translated=pre_translated,
                )
        except discord.HTTPException as e:
            print(f"[twitter page] Failed to update message for #{tweet_id}: HTTP {e.status}: {e}")
            await interaction.followup.send(
                f"❌ Failed to switch page: HTTP {e.status}",
                ephemeral=True,
            )

    async def handle_twitter_translate_interaction(self, interaction: discord.Interaction):
        """
        Stateless handler for twtr:<tweet_id>:en (Translate) and twtr:<tweet_id>:orig (Original).
        Waits up to 2.0s before calling defer() so fast responses keep the '...' button animation.
        """
        custom_id = (interaction.data or {}).get("custom_id", "")
        parts = custom_id.split(":")
        if len(parts) != 3:
            return

        _, tweet_id, mode = parts
        if mode not in ("en", "orig"):
            return

        async def _prepare() -> tuple[str | None, discord.Embed | None]:
            try:
                tweet_data = await self.fetch_tweet(tweet_id)
                if tweet_data is None:
                    return "\u274c Could not load this tweet (it may have been deleted).", None

                if not _has_translatable_text(tweet_data):
                    return "\u2139\ufe0f This post has no text to show.", None

                if mode == "en":
                    if _is_tweet_fully_english(tweet_data):
                        return "\u2139\ufe0f This tweet is already in English.", None

                    translation = await self.translate_tweet(tweet_data)
                    if translation is None:
                        return "\u274c Failed to translate this post right now. Try again later.", None

                    main_text = translation.get("main") or ""
                    quote_text = translation.get("quote") or ""
                    source_lang = (translation.get("source_lang") or "").strip()
                    used_model = (
                        translation.get("model")
                        or os.getenv("GEMINI_MODEL", GEMINI_DEFAULT_MODEL).strip()
                        or GEMINI_DEFAULT_MODEL
                    )
                    title_line = "English Translation"
                    accent_color = discord.Colour(TWITTER_ACCENT_COLOR)
                    if source_lang and source_lang.lower() != "english":
                        footer_line = f"-# \u2022 Translated from {source_lang} with {used_model}"
                    else:
                        footer_line = f"-# \u2022 Translated with {used_model}"
                else:
                    main_text = tweet_data.text or ""
                    quote_text = tweet_data.quote.text if tweet_data.quote else ""
                    title_line = "Original Text"
                    accent_color = discord.Colour(TWITTER_QUOTE_ACCENT_COLOR)
                    footer_line = f"-# \u2022 Original text from @{tweet_data.author_handle}"

                clean_author = tweet_data.author_name.replace("\n", " ").replace("\r", " ").strip()
                body_limit = 2200 if (tweet_data.quote and quote_text) else 3600
                desc_parts: list[str] = [
                    _truncate(main_text, body_limit) if main_text else "*[No text]*"
                ]

                if tweet_data.quote and quote_text:
                    clean_qt_author = tweet_data.quote.author_name.replace("\n", " ").replace("\r", " ").strip()
                    quoted_lines = "\n".join(
                        f"> {line}" if line.strip() else "> \u200b"
                        for line in _truncate(quote_text, 1200).splitlines()
                    )
                    desc_parts.append(
                        f"-# Quoting **{clean_qt_author}** ([@{tweet_data.quote.author_handle}]({tweet_data.quote.url}))\n{quoted_lines}"
                    )

                desc_parts.append(_truncate(footer_line, 200))

                embed = discord.Embed(
                    title=title_line,
                    description="\n\n".join(desc_parts),
                    url=tweet_data.url,
                    color=accent_color,
                )
                embed.set_author(
                    name=f"{clean_author} (@{tweet_data.author_handle})",
                    url=tweet_data.url,
                    icon_url=tweet_data.author_avatar or discord.utils.MISSING,
                )
                return None, embed
            except Exception as e:
                print(f"[twitter translate] Interaction error for #{tweet_id}: {type(e).__name__}: {e}")
                return "\u274c An error occurred while processing this request.", None

        work_task = asyncio.create_task(_prepare())
        deferred = False
        try:
            text_msg, embed = await asyncio.wait_for(asyncio.shield(work_task), timeout=2.0)
        except asyncio.TimeoutError:
            deferred = True
            await interaction.response.defer(ephemeral=True)
            text_msg, embed = await work_task

        send_kwargs: dict = {"ephemeral": True}
        if embed is not None:
            send_kwargs["embed"] = embed
            send_kwargs["allowed_mentions"] = discord.AllowedMentions.none()
        else:
            send_kwargs["content"] = text_msg

        if deferred:
            await interaction.followup.send(**send_kwargs)
        else:
            await interaction.response.send_message(**send_kwargs)
