import asyncio
import os
import re
import time
from urllib.parse import quote, urlencode, urlparse

import aiohttp
import discord
from discord import Message

from .config import (
    BROWSER_UA,
    DISCORDBOT_UA,
    GELBOORU_BAD_SOURCE_TAGS,
    GELBOORU_CACHE_MAX,
    GELBOORU_CACHE_TTL,
    MIME_MAP,
    TIKTOK_NO_MEDIA_BLOCK_KEYWORDS,
    TIKTOK_STRICT_BLOCK_KEYWORDS,
    SOCIAL_LINK_RE,
    TNKTOK_URL_RE,
    TWEET_URL_RE,
)
from .utils import (
    _extract_gelbooru_media_urls,
    _extract_gelbooru_source,
    _extract_gelbooru_tags_by_class,
    _extract_meta_content,
    _is_embed_blocked_tiktok,
    extract_gelbooru_post_id,
    extract_links,
    fix_social_links,
    replace_tnktok_with_kktiktok,
)


class MediaServicesMixin:
    # ------------------------------------------
    # CLOUDFLARE WORKER + KV MEDIA UPLOAD (!relay)
    # ------------------------------------------
    async def upload_attachment_to_worker(
        self, attachment: discord.Attachment
    ) -> str | None:
        """
        Uploads a Discord attachment to Cloudflare Worker KV storage and returns its /img/... URL.
        Returns None if unconfigured, > 25 MB, or upload fails.
        """
        worker_url = os.getenv("GELBOORU_WORKER_URL", "").strip().rstrip("/")
        if not worker_url or not self.http_session or self.http_session.closed:
            return None

        max_kv_bytes = 25 * 1024 * 1024
        if attachment.size > max_kv_bytes:
            return None

        try:
            async with self.http_session.post(
                f"{worker_url}/ingest-media",
                json={
                    "mediaUrl": attachment.url,
                    "filename": attachment.filename,
                    "contentType": attachment.content_type or "",
                },
                headers={"User-Agent": BROWSER_UA},
                timeout=aiohttp.ClientTimeout(total=15),
            ) as resp:
                uploaded_url = (await resp.text(errors="ignore")).strip()
                if 200 <= resp.status < 300 and uploaded_url.startswith("https://"):
                    return uploaded_url
                if resp.status == 413:
                    return None
        except Exception as e:
            print(f"[relay media] Worker /ingest-media error: {e}")

        try:
            data = await attachment.read()
            if len(data) > max_kv_bytes:
                return None

            form = aiohttp.FormData()
            form.add_field(
                "file",
                data,
                filename=attachment.filename,
                content_type=attachment.content_type or "application/octet-stream",
            )
            async with self.http_session.post(
                f"{worker_url}/upload",
                data=form,
                headers={"User-Agent": BROWSER_UA},
                timeout=aiohttp.ClientTimeout(total=25),
            ) as resp:
                uploaded_url = (await resp.text(errors="ignore")).strip()
                if 200 <= resp.status < 300 and uploaded_url.startswith("https://"):
                    return uploaded_url
                print(f"[relay media] Worker /upload error {resp.status}: {uploaded_url}")
        except Exception as e:
            print(f"[relay media] Fallback upload error: {e}")

        return None

    # ------------------------------------------
    # GELBOORU -> CLOUDFLARE WORKER + KV HELPERS
    # ------------------------------------------
    def _get_cached_gelbooru(self, post_id: str) -> str | None:
        entry = self._gelbooru_cache.get(post_id)
        if not entry:
            return None
        url, ts = entry
        if time.monotonic() - ts > GELBOORU_CACHE_TTL:
            self._gelbooru_cache.pop(post_id, None)
            return None
        return url

    def _set_cached_gelbooru(self, post_id: str, fixed_url: str):
        if len(self._gelbooru_cache) >= GELBOORU_CACHE_MAX:
            self._gelbooru_cache.pop(next(iter(self._gelbooru_cache)), None)
        self._gelbooru_cache[post_id] = (fixed_url, time.monotonic())

    async def fetch_gelbooru_metadata(self, post_id: str) -> dict:
        """
        Fetches metadata for a Gelbooru post in one request:
        {primary_url, sample_url, title, desc, source, has_bad_source_tag}.
        """
        empty = {
            "primary_url": None,
            "sample_url": None,
            "title": f"Gelbooru Post #{post_id}",
            "desc": "",
            "source": "",
            "has_bad_source_tag": False,
        }
        if not self.http_session or self.http_session.closed:
            return empty

        page_url = f"https://gelbooru.com/index.php?page=post&s=view&id={post_id}"
        headers = {
            "User-Agent": BROWSER_UA,
            "Referer": "https://gelbooru.com/",
            "Cookie": "fringeBenefits=yup",
        }

        try:
            async with self.http_session.get(page_url, headers=headers) as resp:
                if resp.status == 200:
                    page_html = await resp.text(errors="ignore")
                    primary, sample = _extract_gelbooru_media_urls(page_html)
                    if primary:
                        artists = _extract_gelbooru_tags_by_class(page_html, "tag-type-artist", 3)
                        characters = _extract_gelbooru_tags_by_class(page_html, "tag-type-character", 3)
                        copyrights = _extract_gelbooru_tags_by_class(page_html, "tag-type-copyright", 2)
                        meta_tags = _extract_gelbooru_tags_by_class(page_html, "tag-type-metadata", 50)
                        source = _extract_gelbooru_source(page_html)

                        # Normalize "bad twitter id" (HTML) -> "bad_twitter_id"
                        norm_meta = {t.strip().lower().replace(" ", "_") for t in meta_tags}
                        has_bad_source_tag = bool(norm_meta & GELBOORU_BAD_SOURCE_TAGS)

                        title_parts: list[str] = []
                        if artists:
                            title_parts.append(f"Artist: {', '.join(artists)}")
                        if characters:
                            title_parts.append(", ".join(characters))
                        elif copyrights:
                            title_parts.append(", ".join(copyrights))

                        title = (
                            " — ".join(title_parts) if title_parts else f"Gelbooru Post #{post_id}"
                        )[:200]

                        desc_lines: list[str] = []
                        if copyrights:
                            desc_lines.append(f"Series: {', '.join(copyrights)}")
                        if characters:
                            desc_lines.append(f"Characters: {', '.join(characters)}")
                        if source:
                            desc_lines.append(f"Source: {source}")

                        return {
                            "primary_url": primary,
                            "sample_url": sample,
                            "title": title,
                            "desc": "\n".join(desc_lines)[:340],
                            "source": source,
                            "has_bad_source_tag": has_bad_source_tag,
                        }
        except Exception as e:
            print(f"[gelbooru] HTML fetch error for #{post_id}: {e}")

        api_key = os.getenv("GELBOORU_API_KEY", "").strip()
        user_id = os.getenv("GELBOORU_USER_ID", "").strip()
        if api_key and user_id:
            dapi_url = (
                f"https://gelbooru.com/index.php?page=dapi&s=post&q=index"
                f"&id={post_id}&json=1&api_key={quote(api_key)}&user_id={quote(user_id)}"
            )
            try:
                async with self.http_session.get(
                    dapi_url, headers={"User-Agent": BROWSER_UA}
                ) as resp:
                    if resp.status == 200:
                        data = await resp.json(content_type=None)
                        posts = data.get("post") or []
                        if posts:
                            post = posts[0]
                            file_url = post.get("file_url")
                            sample_url = post.get("sample_url")
                            source = (post.get("source") or "").strip()
                            tags_str = (post.get("tags") or "").strip()
                            tag_set = {t.lower() for t in tags_str.split()}
                            has_bad_source_tag = bool(tag_set & GELBOORU_BAD_SOURCE_TAGS)

                            desc_lines = []
                            if source:
                                desc_lines.append(f"Source: {source}")
                            if tags_str:
                                desc_lines.append(f"Tags: {tags_str[:220]}")
                            return {
                                "primary_url": file_url,
                                "sample_url": sample_url,
                                "title": f"Gelbooru Post #{post_id}",
                                "desc": "\n".join(desc_lines)[:340],
                                "source": source,
                                "has_bad_source_tag": has_bad_source_tag,
                            }
            except Exception as e:
                print(f"[gelbooru] DAPI fallback error for #{post_id}: {e}")

        return empty

    async def _fetch_gelbooru_post(
        self, post_id: str
    ) -> tuple[str | None, str | None, str, str]:
        meta = await self.fetch_gelbooru_metadata(post_id)
        return meta["primary_url"], meta["sample_url"], meta["title"], meta["desc"]

    async def _probe_embeddable_social_url(self, fixed_url: str) -> bool:
        """
        Quick Discordbot probe for non-Twitter social fixer URLs (TikTok/IG/Reddit).
        Returns True only if the page responds 2xx and exposes og/twitter media tags.
        """
        if not self.http_session or self.http_session.closed:
            return False

        # For tnktok, reuse the existing 18+/age-block checker
        if "tnktok.com" in fixed_url.lower():
            return not await self._is_tnktok_url_blocked_http(fixed_url)

        try:
            async with self.http_session.get(
                fixed_url,
                allow_redirects=True,
                headers={"User-Agent": DISCORDBOT_UA},
                timeout=aiohttp.ClientTimeout(total=6),
            ) as resp:
                if resp.status < 200 or resp.status >= 300:
                    return False
                html = (await resp.text(errors="ignore"))[:100_000]
        except Exception:
            return False

        return bool(
            _extract_meta_content(html, "og:video")
            or _extract_meta_content(html, "og:video:url")
            or _extract_meta_content(html, "og:video:secure_url")
            or _extract_meta_content(html, "twitter:player:stream")
            or _extract_meta_content(html, "og:image")
            or _extract_meta_content(html, "twitter:image")
        )

    async def _download_gelbooru_media(
        self, media_url: str
    ) -> tuple[bytes, str, str] | None:
        """Downloads media bytes from Gelbooru, returning (data, filename, mime) or None."""
        if not self.http_session or self.http_session.closed:
            return None

        headers = {
            "User-Agent": BROWSER_UA,
            "Referer": "https://gelbooru.com/",
        }
        max_kv_bytes = 25 * 1024 * 1024

        try:
            async with self.http_session.get(media_url, headers=headers) as resp:
                if resp.status < 200 or resp.status >= 300:
                    print(f"[gelbooru] Media download HTTP {resp.status} for {media_url}")
                    return None

                content_len = resp.headers.get("Content-Length")
                if content_len and content_len.isdigit() and int(content_len) > max_kv_bytes:
                    print(f"[gelbooru] Media too large ({content_len} bytes): {media_url}")
                    return None

                data = await resp.read()
                if len(data) > max_kv_bytes:
                    print(f"[gelbooru] Media exceeded 25MB limit ({len(data)} bytes): {media_url}")
                    return None

                filename = urlparse(media_url).path.split("/")[-1] or "image.jpg"
                ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else "jpg"
                mime = MIME_MAP.get(ext, "application/octet-stream")
                return data, filename, mime
        except Exception as e:
            print(f"[gelbooru] Media download error for {media_url}: {e}")
            return None

    async def _shorten_isgd(self, long_url: str) -> str:
        """Shortens a URL with is.gd, falling back to the original URL on error."""
        if not self.http_session or self.http_session.closed:
            return long_url
        try:
            api = f"https://is.gd/create.php?format=simple&url={quote(long_url, safe='')}"
            async with self.http_session.get(
                api,
                headers={"User-Agent": BROWSER_UA},
                timeout=aiohttp.ClientTimeout(total=6),
            ) as resp:
                short = (await resp.text(errors="ignore")).strip()
                if 200 <= resp.status < 300 and short.startswith("https://"):
                    return short
        except Exception as e:
            print(f"[gelbooru] is.gd shorten failed: {e}")
        return long_url

    async def fix_gelbooru_link(self, url: str, prefetched: dict | None = None) -> str:
        """
        Fixes a Gelbooru post link via Cloudflare Worker + KV:
        1) Uses in-memory cache if recently fixed.
        2) Tries fast Worker /ingest (Worker fetches directly from Gelbooru -> zero bot upload).
        3) Falls back to bot download + Worker /upload if /ingest isn't available or fails.

        If `prefetched` (from fetch_gelbooru_metadata) is supplied, Gelbooru metadata is not
        re-fetched — saves a redundant round-trip when falling back from source verification.
        """
        post_id = extract_gelbooru_post_id(url)
        if not post_id:
            return url

        cached = self._get_cached_gelbooru(post_id)
        if cached:
            return cached

        worker_url = os.getenv("GELBOORU_WORKER_URL", "").strip().rstrip("/")
        if not worker_url:
            print("[gelbooru] GELBOORU_WORKER_URL is not configured in .env")
            return url

        if not self.http_session or self.http_session.closed:
            return url

        if prefetched is not None:
            primary_url = prefetched.get("primary_url")
            sample_url = prefetched.get("sample_url")
            title = prefetched.get("title") or f"Gelbooru Post #{post_id}"
            desc = prefetched.get("desc") or ""
        else:
            primary_url, sample_url, title, desc = await self._fetch_gelbooru_post(post_id)
        if not primary_url:
            print(f"[gelbooru] Could not find media URL for post #{post_id}")
            return url

        try:
            async with self.http_session.post(
                f"{worker_url}/ingest",
                json={
                    "id": post_id,
                    "mediaUrl": primary_url,
                    "sampleUrl": sample_url or "",
                    "title": title,
                    "desc": desc,
                },
                headers={"User-Agent": BROWSER_UA},
                timeout=aiohttp.ClientTimeout(total=15),
            ) as resp:
                short_url = (await resp.text(errors="ignore")).strip()
                if 200 <= resp.status < 300 and short_url.startswith("https://"):
                    self._set_cached_gelbooru(post_id, short_url)
                    return short_url
                print(f"[gelbooru] Worker /ingest returned {resp.status}, falling back to /upload")
        except Exception as e:
            print(f"[gelbooru] Worker /ingest exception ({e}), falling back to /upload")

        media = await self._download_gelbooru_media(primary_url)
        if not media and sample_url and sample_url != primary_url:
            media = await self._download_gelbooru_media(sample_url)

        if not media:
            return url

        data, filename, mime = media
        form = aiohttp.FormData()
        form.add_field("file", data, filename=filename, content_type=mime)
        form.add_field("id", post_id)
        form.add_field("t", title)
        form.add_field("d", desc)

        try:
            async with self.http_session.post(
                f"{worker_url}/upload",
                data=form,
                headers={"User-Agent": BROWSER_UA},
                timeout=aiohttp.ClientTimeout(total=25),
            ) as resp:
                result_url = (await resp.text(errors="ignore")).strip()
                if resp.status < 200 or resp.status >= 300 or not result_url.startswith("https://"):
                    print(f"[gelbooru] Worker /upload error {resp.status}: {result_url}")
                    return url
        except Exception as e:
            print(f"[gelbooru] Worker /upload exception: {e}")
            return url

        if f"{worker_url}/e/" in result_url:
            self._set_cached_gelbooru(post_id, result_url)
            return result_url

        query = urlencode({"id": post_id, "img": result_url, "t": title, "d": desc})
        short_url = await self._shorten_isgd(f"{worker_url}/?{query}")
        self._set_cached_gelbooru(post_id, short_url)
        return short_url

    async def fix_any_link(self, url: str) -> str:
        """
        Fixes social links or Gelbooru links.
        For Gelbooru (used by batch 2+ links and !1/!2 picks): tries the post's live,
        verified source first (Twitter/X -> fixvx.com, TikTok/IG/Reddit -> verified fixer),
        falling back to the Gelbooru KV card (reusing already-fetched metadata).
        """
        post_id = extract_gelbooru_post_id(url)
        if post_id:
            meta = await self.fetch_gelbooru_metadata(post_id)
            raw_source = (meta.get("source") or "").strip()
            src_links = extract_links(raw_source) if raw_source else []
            source_url = src_links[0] if src_links else ""
            bad_source = bool(meta.get("has_bad_source_tag"))

            if source_url and not bad_source:
                tw_match = TWEET_URL_RE.search(source_url)
                if tw_match:
                    tweet_id = tw_match.group(2)
                    tweet_data = await self.fetch_tweet(tweet_id)
                    if tweet_data is not None and tweet_data.media:
                        print(f"[gelbooru->source][batch] Used live tweet #{tweet_id} for Gelbooru #{post_id}")
                        return fix_social_links(f"https://x.com/{tweet_data.author_handle}/status/{tweet_id}")
                elif SOCIAL_LINK_RE.search(source_url):
                    fixed_source = fix_social_links(source_url)
                    if await self._probe_embeddable_social_url(fixed_source):
                        print(f"[gelbooru->source][batch] Used verified social source for Gelbooru #{post_id}: {fixed_source}")
                        return fixed_source

            return await self.fix_gelbooru_link(url, prefetched=meta)

        return fix_social_links(url)

    # ------------------------------------------
    # TIKTOK 18+ DETECTION HELPERS
    # ------------------------------------------
    def _schedule_tnktok_check(self, msg: Message):
        if "tnktok.com" in msg.content.lower():
            self._tnktok_watch_ids.add(msg.id)
            asyncio.create_task(self._verify_tnktok_links(msg))

    async def _is_tnktok_url_blocked_http(self, url: str) -> bool:
        """Fetches the tnktok URL as Discordbot and checks if it's blocked (18+/age-restricted)."""
        if not self.http_session or self.http_session.closed:
            return False

        try:
            async with self.http_session.get(
                url,
                allow_redirects=True,
                headers={"User-Agent": DISCORDBOT_UA},
                timeout=aiohttp.ClientTimeout(total=8),
            ) as resp:
                if resp.status in (403, 451):
                    return True
                if resp.status >= 400:
                    return False

                html = (await resp.text(errors="ignore"))[:100_000]
        except Exception as e:
            print(f"[tnktok check] HTTP error for {url}: {e}")
            return False

        og_video = (
            _extract_meta_content(html, "og:video")
            or _extract_meta_content(html, "og:video:url")
            or _extract_meta_content(html, "og:video:secure_url")
            or _extract_meta_content(html, "twitter:player:stream")
        )
        if og_video:
            return False

        og_image = (
            _extract_meta_content(html, "og:image")
            or _extract_meta_content(html, "twitter:image")
        )
        meta_text = " ".join(
            filter(
                None,
                [
                    _extract_meta_content(html, "og:title"),
                    _extract_meta_content(html, "og:description"),
                    _extract_meta_content(html, "twitter:title"),
                    _extract_meta_content(html, "twitter:description"),
                ],
            )
        ).lower()

        if og_image:
            return any(kw in meta_text for kw in TIKTOK_STRICT_BLOCK_KEYWORDS)

        body_text = re.sub(r'<[^>]+>', ' ', html).lower()
        combined = f"{meta_text} {body_text[:4000]}"
        return any(kw in combined for kw in TIKTOK_NO_MEDIA_BLOCK_KEYWORDS)

    async def _edit_tnktok_urls_to_kktiktok(self, msg: Message, urls_to_replace: set[str]):
        """Safely edits a bot message to swap blocked tnktok URLs to kktiktok.com."""
        if not urls_to_replace:
            return

        lock = self._tnktok_edit_locks.setdefault(msg.id, asyncio.Lock())
        async with lock:
            try:
                fresh_msg = await msg.channel.fetch_message(msg.id)
            except (discord.NotFound, discord.HTTPException):
                return

            new_content = fresh_msg.content
            for url in urls_to_replace:
                if url in new_content:
                    new_content = new_content.replace(url, replace_tnktok_with_kktiktok(url))

            if new_content != fresh_msg.content:
                try:
                    await fresh_msg.edit(
                        content=new_content,
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
                    print(f"[tnktok -> kktiktok] Updated message {fresh_msg.id}")
                except discord.HTTPException as e:
                    print(f"[tnktok -> kktiktok] Failed to edit message {fresh_msg.id}: {e}")

    async def _check_msg_embeds_for_tnktok(self, msg: Message):
        tnktok_urls = list(dict.fromkeys(TNKTOK_URL_RE.findall(msg.content)))
        if not tnktok_urls or not msg.embeds:
            return

        all_links = extract_links(msg.content)
        single_tnktok_only = len(all_links) == 1 and len(tnktok_urls) == 1
        blocked_urls: set[str] = set()

        for embed in msg.embeds:
            if _is_embed_blocked_tiktok(embed, single_tnktok_only=single_tnktok_only):
                embed_path = urlparse(embed.url or "").path.rstrip("/")
                matched = [
                    u for u in tnktok_urls
                    if embed_path and urlparse(u).path.rstrip("/") == embed_path
                ]
                if matched:
                    blocked_urls.update(matched)
                elif len(tnktok_urls) == 1:
                    blocked_urls.add(tnktok_urls[0])

        if blocked_urls:
            await self._edit_tnktok_urls_to_kktiktok(msg, blocked_urls)

    async def _verify_tnktok_links(self, sent_msg: Message):
        """Checks tnktok links via HTTP probe + Discord embed inspection and swaps 18+ blocked ones."""
        try:
            tnktok_urls = list(dict.fromkeys(TNKTOK_URL_RE.findall(sent_msg.content)))
            if not tnktok_urls:
                return

            results = await asyncio.gather(
                *(self._is_tnktok_url_blocked_http(url) for url in tnktok_urls),
                return_exceptions=True,
            )
            blocked_urls = {
                url
                for url, res in zip(tnktok_urls, results)
                if res is True
            }

            if blocked_urls:
                await self._edit_tnktok_urls_to_kktiktok(sent_msg, blocked_urls)
                tnktok_urls = [u for u in tnktok_urls if u not in blocked_urls]
                if not tnktok_urls:
                    return

            await asyncio.sleep(3.5)
            try:
                fresh_msg = await sent_msg.channel.fetch_message(sent_msg.id)
            except (discord.NotFound, discord.HTTPException):
                return

            await self._check_msg_embeds_for_tnktok(fresh_msg)
        except Exception as e:
            print(f"[tnktok verify] Unexpected error: {e}")
        finally:
            self._tnktok_watch_ids.discard(sent_msg.id)
            self._tnktok_edit_locks.pop(sent_msg.id, None)