import html as html_lib
import re
from urllib.parse import parse_qs, urlparse

import discord

from .config import (
    BLUR_EMOJIS,
    PROBLEM_CHILD_ROLE_ID,
    DEAD_TWEET_KEYWORDS,
    SOCIAL_LINK_RE,
    TIKTOK_NO_MEDIA_BLOCK_KEYWORDS,
    TIKTOK_STRICT_BLOCK_KEYWORDS,
    TWEET_URL_RE,
)


def extract_links(text: str) -> list[str]:
    """Extracts all URLs from a message in order."""
    return [link.rstrip(".,)") for link in re.findall(r'https?://[^\s<>|]+', text)]


def extract_link_matches(text: str) -> list[tuple[str, re.Match]]:
    """Extracts (cleaned_url, regex_match) pairs in order."""
    return [
        (m.group(0).rstrip(".,)"), m)
        for m in re.finditer(r'https?://[^\s<>|]+', text)
    ]


def extract_tweet_id(url: str) -> str | None:
    m = TWEET_URL_RE.search(url)
    return m.group(2) if m else None


def extract_gelbooru_post_id(url: str) -> str | None:
    """Returns the Gelbooru post ID if url is a Gelbooru post view link, else None."""
    try:
        parsed = urlparse(url)
    except ValueError:
        return None
    if parsed.netloc.lower() not in ("gelbooru.com", "www.gelbooru.com"):
        return None
    if parsed.path != "/index.php":
        return None
    qs = parse_qs(parsed.query)
    if qs.get("page") != ["post"] or qs.get("s") != ["view"]:
        return None
    post_id = (qs.get("id") or [""])[0]
    return post_id if post_id.isdigit() else None


def fix_social_links(text: str) -> str:
    """Finds raw social media links and replaces them with embedding-friendly domains."""
    text = re.sub(
        r'https?://(?:www\.|mobile\.)?(twitter\.com|x\.com|cunnyx\.com)',
        'https://fixvx.com',
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(
        r'https?://(?:www\.|m\.|vm\.|vt\.)?tiktok\.com',
        'https://tnktok.com',
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(
        r'https?://(?:www\.)?instagram\.com',
        'https://oginstagram.com',
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(
        r'https?://(?:www\.|old\.|new\.|np\.)?reddit\.com',
        'https://vxreddit.com',
        text,
        flags=re.IGNORECASE,
    )
    return text


def replace_tnktok_with_kktiktok(url: str) -> str:
    """Replaces the tnktok domain in a URL with kktiktok.com."""
    return re.sub(
        r'^https?://(?:[a-z0-9-]+\.)?tnktok\.com',
        'https://kktiktok.com',
        url,
        flags=re.IGNORECASE,
    )


def format_masked_link(index: int, url: str, spoiler: bool = False) -> str:
    """Formats a URL as [[1]](url), optionally wrapped in spoiler tags."""
    safe_url = url.replace("(", "%28").replace(")", "%29")
    masked = f"[[{index}]]({safe_url})"
    return f"||{masked}||" if spoiler else masked


def _is_link_spoilered(text: str, match: re.Match) -> bool:
    """True if the given URL match sits entirely inside a ||...|| spoiler region."""
    if text[:match.start()].count("||") % 2 != 1:
        return False
    return "||" in text[match.end():]


def all_social_links_spoilered(text: str) -> bool:
    """
    True if the text contains at least one social link AND every single one
    is already wrapped in ||...||.
    """
    matches = list(SOCIAL_LINK_RE.finditer(text))
    if not matches:
        return False
    return all(_is_link_spoilered(text, m) for m in matches)



def _normalize_emoji(text: str) -> str:
    """Strips invisible variation selectors so emojis match reliably."""
    return text.replace("\ufe0f", "")

def is_problem_child(user) -> bool:
    """True if the user is a guild Member holding PROBLEM_CHILD_ROLE_ID."""
    roles = getattr(user, "roles", None)
    if not roles:
        return False
    return any(r.id == PROBLEM_CHILD_ROLE_ID for r in roles)


def has_blur_emoji(text: str) -> bool:
    """True if text contains a !t command with a blur-triggering emoji (e.g. !t <blood drop>)."""
    if not text or not BLUR_EMOJIS:
        return False
    m = re.search(r'(?:^|\s)!t\b(.*)$', text, re.IGNORECASE | re.DOTALL)
    if not m:
        return False
    norm_tail = _normalize_emoji(m.group(1))
    return any(_normalize_emoji(e) in norm_tail for e in BLUR_EMOJIS)



def _extract_meta_content(html: str, prop: str) -> str | None:
    """Extracts content from an HTML <meta> tag by property or name."""
    p = re.escape(prop)
    m = re.search(
        rf'<meta[^>]+(?:property|name)=["\']{p}["\'][^>]+content=["\']([^"\']*)["\']',
        html,
        re.IGNORECASE,
    )
    if m:
        return m.group(1)
    m = re.search(
        rf'<meta[^>]+content=["\']([^"\']*)["\'][^>]+(?:property|name)=["\']{p}["\']',
        html,
        re.IGNORECASE,
    )
    return m.group(1) if m else None


def _extract_gelbooru_tags_by_class(page_html: str, cls: str, limit: int) -> list[str]:
    items: list[str] = []
    for li_match in re.finditer(
        rf'<li\b[^>]*class=["\'][^"\']*\b{re.escape(cls)}\b[^"\']*["\'][^>]*>(.*?)</li>',
        page_html,
        re.IGNORECASE | re.DOTALL,
    ):
        li_body = li_match.group(1)
        a_matches = re.findall(r'<a\b[^>]*>(.*?)</a>', li_body, re.IGNORECASE | re.DOTALL)
        if a_matches:
            raw_name = re.sub(r'<[^>]+>', '', a_matches[-1])
            name = html_lib.unescape(raw_name).strip()
            if name:
                items.append(name)
        if len(items) >= limit:
            break
    return items


def _extract_gelbooru_source(page_html: str) -> str:
    for li_match in re.finditer(r'<li\b[^>]*>(.*?)</li>', page_html, re.IGNORECASE | re.DOTALL):
        li_body = li_match.group(1)
        plain = html_lib.unescape(re.sub(r'<[^>]+>', '', li_body)).strip()
        if re.match(r'^Source:\s*', plain, re.IGNORECASE):
            href_m = re.search(r'<a\b[^>]*href=["\']([^"\']+)["\']', li_body, re.IGNORECASE)
            if href_m:
                return html_lib.unescape(href_m.group(1)).strip()
            return re.sub(r'^Source:\s*', '', plain, flags=re.IGNORECASE).strip()
    return ""


def _extract_gelbooru_media_urls(page_html: str) -> tuple[str | None, str | None]:
    """Returns (primary_media_url, fallback_sample_url) from a Gelbooru post HTML page."""
    primary: str | None = None
    sample: str | None = None

    for a_m in re.finditer(
        r'<a\b[^>]*href=["\']([^"\']*/images/[^"\']+)["\'][^>]*>(.*?)</a>',
        page_html,
        re.IGNORECASE | re.DOTALL,
    ):
        text = html_lib.unescape(re.sub(r'<[^>]+>', '', a_m.group(2))).strip().lower()
        if text == "original image":
            primary = html_lib.unescape(a_m.group(1)).strip()
            break

    if not primary:
        any_img = re.search(
            r'<a\b[^>]*href=["\']([^"\']*/images/[^"\']+)["\']',
            page_html,
            re.IGNORECASE,
        )
        if any_img:
            primary = html_lib.unescape(any_img.group(1)).strip()

    if not primary:
        vid_m = re.search(
            r'<video\b[^>]*>.*?<source\b[^>]*src=["\']([^"\']+)["\']',
            page_html,
            re.IGNORECASE | re.DOTALL,
        )
        if vid_m:
            primary = html_lib.unescape(vid_m.group(1)).strip()

    img_m = re.search(
        r'<img\b[^>]*id=["\']image["\'][^>]*src=["\']([^"\']+)["\']',
        page_html,
        re.IGNORECASE,
    )
    if not img_m:
        img_m = re.search(
            r'<img\b[^>]*src=["\']([^"\']+)["\'][^>]*id=["\']image["\']',
            page_html,
            re.IGNORECASE,
        )
    if img_m:
        sample = html_lib.unescape(img_m.group(1)).strip()
        if not primary:
            primary = sample

    if primary and primary.startswith("//"):
        primary = f"https:{primary}"
    if sample and sample.startswith("//"):
        sample = f"https:{sample}"

    return primary, sample


def _extract_raw_component_info(components: list) -> tuple[str, bool]:
    """
    Recursively inspects raw Discord Components (including Components V2)
    and returns (lowercased_text, has_media).
    """
    texts: list[str] = []
    has_media = False

    def _walk(node):
        nonlocal has_media
        if isinstance(node, list):
            for item in node:
                _walk(item)
            return
        if not isinstance(node, dict):
            return

        for key in ("content", "label", "description", "title"):
            val = node.get(key)
            if isinstance(val, str) and val.strip():
                texts.append(val.strip())

        if isinstance(node.get("media"), dict) and node["media"].get("url"):
            has_media = True

        for child_key in ("components", "items", "accessory"):
            if child_key in node:
                _walk(node[child_key])

    _walk(components)
    return " ".join(texts).lower(), has_media


def _is_embed_dead_tweet(embed: discord.Embed) -> bool:
    """True if a Discord Embed looks like a vxTwitter/fixvx/fxtwitter failed/deleted/suspended tweet."""
    if (embed.video and embed.video.url) or (embed.image and embed.image.url):
        return False

    embed_text = " ".join(
        filter(
            None,
            [
                embed.title,
                embed.description,
                embed.author.name if embed.author else None,
                embed.footer.text if embed.footer else None,
            ],
        )
    ).lower()

    return any(kw in embed_text for kw in DEAD_TWEET_KEYWORDS)


def _is_embed_blocked_tiktok(embed: discord.Embed, single_tnktok_only: bool = False) -> bool:
    """True if a Discord Embed looks like a blocked/18+ tnktok error embed."""
    has_video = bool(embed.video and embed.video.url)
    has_image = bool(embed.image and embed.image.url)
    if has_video:
        return False

    embed_url = (embed.url or "").lower()
    provider_text = " ".join(
        filter(
            None,
            [
                embed.provider.name if embed.provider else None,
                embed.footer.text if embed.footer else None,
            ],
        )
    ).lower()

    is_tiktok = (
        single_tnktok_only
        or "tnktok.com" in embed_url
        or "tiktok.com" in embed_url
        or "fxtiktok" in provider_text
        or "tnktok" in provider_text
        or "tiktok" in provider_text
    )
    if not is_tiktok:
        return False

    embed_text = " ".join(
        filter(
            None,
            [
                embed.title,
                embed.description,
                embed.author.name if embed.author else None,
                embed.footer.text if embed.footer else None,
            ],
        )
    ).lower()

    if not has_image:
        return any(kw in embed_text for kw in TIKTOK_NO_MEDIA_BLOCK_KEYWORDS)
    return any(kw in embed_text for kw in TIKTOK_STRICT_BLOCK_KEYWORDS)


def build_batch_reply_chunks(
    link_lines: list[str],
    mentions: list[str],
    max_len: int = 1950,
    mention_chunk_size: int = 70,
    sep: str = "\n",
    line_prefix: str = "",
) -> list[str]:
    """
    Packs link items and optional spoilered !t mentions into one reply,
    always putting the tags on their own subscript line below the links.
    """
    chunks: list[str] = []
    current = ""

    for line in link_lines:
        candidate = f"{current}{sep}{line}" if current else f"{line_prefix}{line}"
        if len(candidate) <= max_len:
            current = candidate
        else:
            if current:
                chunks.append(current)
            current = f"{line_prefix}{line}"
    if current:
        chunks.append(current)

    if not mentions:
        return chunks

    idx = 0
    if chunks:
        last_chunk = chunks[-1]
        prefix = "\n-# ||"
        suffix = "||"

        batch: list[str] = []
        while idx < len(mentions) and len(batch) < mention_chunk_size:
            trial = " ".join([*batch, mentions[idx]])
            if len(last_chunk) + len(prefix) + len(trial) + len(suffix) <= max_len:
                batch.append(mentions[idx])
                idx += 1
            else:
                break

        if batch:
            chunks[-1] = f"{last_chunk}{prefix}{' '.join(batch)}{suffix}"

    while idx < len(mentions):
        batch = []
        while idx < len(mentions) and len(batch) < mention_chunk_size:
            trial = " ".join([*batch, mentions[idx]])
            if len("-# ||" + trial + "||") <= max_len:
                batch.append(mentions[idx])
                idx += 1
            else:
                break
        if not batch:
            batch.append(mentions[idx])
            idx += 1
        chunks.append(f"-# ||{' '.join(batch)}||")

    return chunks