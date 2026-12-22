import asyncio
import os

import aiohttp
import discord
from discord import Message

from .config import (
    ARCHIVE_PRUNE_GUILD_ID,
    BLUR_ROLE_ID,
    DEAD_TWEET_KEYWORDS,
    DISCORDBOT_UA,
    TWEET_URL_RE,
)
from .utils import (
    _extract_raw_component_info,
    _is_embed_dead_tweet,
    _is_link_spoilered,
    extract_link_matches,
    extract_links,
    extract_tweet_id,
    format_masked_link,
)


class TweetArchiveMixin:
    async def _get_archived_tweet_url(self, tweet_id: str, log_miss: bool = False) -> str | None:
        """Returns {worker_url}/t/{tweet_id} if this tweet is archived in Cloudflare KV."""
        worker_url = os.getenv("GELBOORU_WORKER_URL", "").strip().rstrip("/")
        if not worker_url or not self.http_session or self.http_session.closed:
            if log_miss:
                print(f"[tweet archive][SKIP] Tweet #{tweet_id}: GELBOORU_WORKER_URL not set or session closed")
            return None

        archive_url = f"{worker_url}/t/{tweet_id}"
        try:
            async with self.http_session.head(
                archive_url,
                timeout=aiohttp.ClientTimeout(total=5),
            ) as resp:
                if resp.status == 200:
                    return archive_url
                if log_miss:
                    print(f"[tweet archive][MISS] Tweet #{tweet_id}: HEAD /t/{tweet_id} -> HTTP {resp.status}")
        except Exception as e:
            print(f"[tweet archive] HEAD check failed for {tweet_id}: {e}")
        return None

    async def prune_archived_tweet(self, tweet_id: str) -> tuple[bool, str]:
        """Immediately deletes an archived tweet + its media from KV storage."""
        worker_url = os.getenv("GELBOORU_WORKER_URL", "").strip().rstrip("/")
        if not worker_url or not self.http_session or self.http_session.closed:
            return False, "❌ `GELBOORU_WORKER_URL` is not configured or HTTP session is unavailable."

        if not await self._get_archived_tweet_url(tweet_id, log_miss=True):
            return False, f"ℹ️ Tweet `#{tweet_id}` was not found in KV storage."

        try:
            async with self.http_session.delete(
                f"{worker_url}/t/{tweet_id}",
                timeout=aiohttp.ClientTimeout(total=8),
            ) as resp:
                body = (await resp.text(errors="ignore")).strip()
                if 200 <= resp.status < 300:
                    print(f"[tweet archive][MANUAL-PRUNE] Tweet #{tweet_id} -> deleted ({body})")
                    detail = f" ({body})" if body else ""
                    return True, f"✅ Pruned tweet `#{tweet_id}` from KV storage{detail}."
                if resp.status == 404:
                    return False, f"ℹ️ Tweet `#{tweet_id}` was not found in KV storage."
                print(f"[tweet archive][MANUAL-PRUNE-ERR] Tweet #{tweet_id} HTTP {resp.status}: {body}")
                return False, f"❌ Failed to prune tweet `#{tweet_id}` (HTTP {resp.status}: `{body[:200]}`)."
        except Exception as e:
            print(f"[tweet archive][MANUAL-PRUNE-ERR] Tweet #{tweet_id}: {e}")
            return False, f"❌ Error pruning tweet `#{tweet_id}`: `{e}`"

    async def _delete_archived_tweet(self, tweet_id: str, guild_id: int | None, log_miss: bool = False):
        """Deletes a used tweet archive + its media from KV when live embed succeeded in target server."""
        if guild_id != ARCHIVE_PRUNE_GUILD_ID:
            if log_miss:
                print(f"[tweet archive][SKIP] Tweet #{tweet_id}: guild_id={guild_id} != {ARCHIVE_PRUNE_GUILD_ID}")
            return

        worker_url = os.getenv("GELBOORU_WORKER_URL", "").strip().rstrip("/")
        if not worker_url or not self.http_session or self.http_session.closed:
            return

        if not await self._get_archived_tweet_url(tweet_id, log_miss=log_miss):
            return

        try:
            async with self.http_session.delete(
                f"{worker_url}/t/{tweet_id}",
                timeout=aiohttp.ClientTimeout(total=8),
            ) as resp:
                body = await resp.text(errors="ignore")
                if 200 <= resp.status < 300:
                    print(
                        f"[tweet archive][PRUNE] Tweet #{tweet_id} embedded live in guild {guild_id} "
                        f"-> deleted saved copy ({body})"
                    )
                else:
                    print(f"[tweet archive][PRUNE-ERR] Tweet #{tweet_id} HTTP {resp.status}: {body}")
        except Exception as e:
            print(f"[tweet archive][PRUNE-ERR] Tweet #{tweet_id}: {e}")

    async def _probe_tweet_url_status(self, url: str) -> str:
        """
        Probes a fixer URL as Discordbot.
        Returns 'dead', 'alive', or 'unknown'.
        """
        if not self.http_session or self.http_session.closed:
            return "unknown"
        try:
            async with self.http_session.get(
                url,
                allow_redirects=True,
                headers={"User-Agent": DISCORDBOT_UA},
                timeout=aiohttp.ClientTimeout(total=6),
            ) as resp:
                if resp.status == 404:
                    return "dead"
                if resp.status >= 400:
                    return "unknown"
                html = (await resp.text(errors="ignore"))[:50_000].lower()
                if any(kw in html for kw in DEAD_TWEET_KEYWORDS):
                    return "dead"
                if any(tag in html for tag in ("og:description", "og:image", "og:video", "twitter:image")):
                    return "alive"
                return "unknown"
        except Exception:
            return "unknown"

    def _schedule_dead_tweet_check(self, msg: Message, is_test: bool = False):
        if TWEET_URL_RE.search(msg.content):
            self._tweet_watch_ids.add(msg.id)
            asyncio.create_task(self._verify_dead_tweets(msg, is_test=is_test))

    def _schedule_external_dead_tweet_watch(
        self,
        watched_msg: Message,
        original_msg: Message,
        is_keto_reply: bool,
        is_test: bool = False,
    ):
        """
        Watches a Keto reply or a user single-link message for dead vs live tweet embeds.
        - Dead + archived -> pulls saved copy (kept for 90 days).
        - Live + archived (in ARCHIVE_PRUNE_GUILD_ID, non-!test) -> prunes saved copy.
        """
        m = TWEET_URL_RE.search(watched_msg.content) or TWEET_URL_RE.search(original_msg.content)
        if not m:
            print(
                f"[tweet archive][WATCH-SKIP] msg={watched_msg.id} orig={original_msg.id} "
                f"keto={is_keto_reply}: no tweet ID found"
            )
            return

        tweet_id = m.group(2)
        guild_id = (
            watched_msg.guild.id
            if watched_msg.guild
            else (original_msg.guild.id if original_msg.guild else None)
        )

        self._external_dead_tweet_watch[watched_msg.id] = {
            "channel_id": watched_msg.channel.id,
            "guild_id": guild_id,
            "original_id": original_msg.id,
            "tweet_id": tweet_id,
            "is_keto_reply": is_keto_reply,
            "is_test": is_test,
        }
        print(
            f"[tweet archive][WATCH+] tweet=#{tweet_id} watched={watched_msg.id} "
            f"orig={original_msg.id} keto={is_keto_reply} guild={guild_id} test={is_test}"
        )
        asyncio.create_task(self._verify_external_dead_tweet(watched_msg.id))

    def _schedule_unhandled_tweet_watch(self, original_msg: Message, is_test: bool = False):
        """
        Fallback watcher for single raw x.com/twitter.com links:
        if Keto never replies (e.g., silently ignores a dead tweet), checks KV archive.
        """
        m = TWEET_URL_RE.search(original_msg.content)
        if not m:
            return
        tweet_id = m.group(2)
        asyncio.create_task(self._verify_unhandled_tweet(original_msg, tweet_id, is_test=is_test))

    async def _verify_unhandled_tweet(self, original_msg: Message, tweet_id: str, is_test: bool = False):
        try:
            await asyncio.sleep(5.0)
            if original_msg.id in self._keto_claimed_originals:
                return

            archive_url = await self._get_archived_tweet_url(tweet_id)
            if not archive_url:
                return

            if await self._probe_tweet_url_status(f"https://fixvx.com/i/status/{tweet_id}") != "dead":
                return

            has_blur_role = any(r.id == BLUR_ROLE_ID for r in original_msg.role_mentions)
            orig_link_matches = extract_link_matches(original_msg.content)
            is_orig_spoilered = any(
                _is_link_spoilered(original_msg.content, m)
                for u, m in orig_link_matches
                if extract_tweet_id(u) == tweet_id
            )
            display_url = f"{format_masked_link(1, archive_url, spoiler=(has_blur_role or is_orig_spoilered))} (Archived)"

            sent = await original_msg.reply(
                content=f"-# {display_url}",
                allowed_mentions=discord.AllowedMentions.none(),
                mention_author=False,
                silent=is_test,
            )
            print(
                f"[tweet archive][KEEP] Keto did not reply; posted archive fallback {archive_url} "
                f"for dead tweet #{tweet_id} (saved copy kept for 90-day TTL)"
            )
            self._issue_suppression_token(original_msg, source="relay", reply_id=sent.id)
        except Exception as e:
            print(f"[tweet archive unhandled] Error: {e}")
        finally:
            self._keto_claimed_originals.discard(original_msg.id)

    async def _replace_dead_tweets_in_bot_msg(self, msg: Message) -> set[str]:
        """
        Checks embeds on a bot message; swaps dead tweet URLs to KV archive URLs if archived.
        Returns the set of tweet IDs that were swapped (kept in KV).
        """
        tweet_matches = list(TWEET_URL_RE.finditer(msg.content))
        if not tweet_matches:
            return set()

        dead_embeds = [e for e in msg.embeds if _is_embed_dead_tweet(e)]
        if not dead_embeds:
            return set()

        urls_to_swap: dict[str, str] = {}
        swapped_ids: set[str] = set()
        matched_ids_from_embeds = {
            tid for e in dead_embeds if (tid := extract_tweet_id(e.url or "")) is not None
        }

        if len(tweet_matches) == 1:
            full_url, tweet_id = tweet_matches[0].group(0), tweet_matches[0].group(2)
            archive_url = await self._get_archived_tweet_url(tweet_id)
            if archive_url:
                urls_to_swap[full_url] = archive_url
                swapped_ids.add(tweet_id)
        else:
            async def _check_one(full_url: str, tid: str):
                archive_url = await self._get_archived_tweet_url(tid)
                if not archive_url:
                    return
                if tid in matched_ids_from_embeds or (await self._probe_tweet_url_status(full_url)) == "dead":
                    urls_to_swap[full_url] = archive_url
                    swapped_ids.add(tid)

            await asyncio.gather(*(_check_one(m.group(0), m.group(2)) for m in tweet_matches))

        if not urls_to_swap:
            return set()

        lock = self._tweet_edit_locks.setdefault(msg.id, asyncio.Lock())
        async with lock:
            try:
                fresh = await msg.channel.fetch_message(msg.id)
            except (discord.NotFound, discord.HTTPException):
                return set()

            new_content = fresh.content
            for dead_url, archive_url in urls_to_swap.items():
                if dead_url in new_content:
                    new_content = new_content.replace(dead_url, archive_url)
                    end = new_content.find(archive_url) + len(archive_url)
                    if new_content[end : end + 1] == ")":
                        end += 1
                    if new_content[end : end + 2] == "||":
                        end += 2
                    if not new_content[end : end + 11].startswith(" (Archived)"):
                        new_content = new_content[:end] + " (Archived)" + new_content[end:]

            if new_content != fresh.content:
                try:
                    await fresh.edit(
                        content=new_content,
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
                    print(
                        f"[tweet archive][KEEP] Swapped dead tweet(s) {sorted(swapped_ids)} "
                        f"in bot msg {fresh.id} (saved copy kept for 90-day TTL)"
                    )
                except discord.HTTPException as e:
                    print(f"[tweet archive] Failed to edit bot msg {fresh.id}: {e}")
                    return set()

        return swapped_ids

    async def _verify_dead_tweets(self, sent_msg: Message, is_test: bool = False):
        try:
            guild_id = sent_msg.guild.id if sent_msg.guild else None
            expected_embeds = min(len(extract_links(sent_msg.content)), 5)
            fresh: Message | None = None

            for delay in (4.0, 4.0):
                await asyncio.sleep(delay)
                try:
                    fresh = await sent_msg.channel.fetch_message(sent_msg.id)
                except (discord.NotFound, discord.HTTPException):
                    return

                await self._replace_dead_tweets_in_bot_msg(fresh)
                try:
                    fresh = await sent_msg.channel.fetch_message(sent_msg.id)
                except (discord.NotFound, discord.HTTPException):
                    return

                if len(fresh.embeds) >= expected_embeds:
                    break

            if not fresh or is_test or guild_id != ARCHIVE_PRUNE_GUILD_ID:
                return

            remaining_matches = list(TWEET_URL_RE.finditer(fresh.content))
            if not remaining_matches or not fresh.embeds:
                return

            healthy_embed_ids = {
                tid
                for e in fresh.embeds
                if not _is_embed_dead_tweet(e) and (tid := extract_tweet_id(e.url or "")) is not None
            }
            dead_embed_ids = {
                tid
                for e in fresh.embeds
                if _is_embed_dead_tweet(e) and (tid := extract_tweet_id(e.url or "")) is not None
            }

            async def _maybe_prune(full_url: str, tid: str):
                if tid in dead_embed_ids:
                    return
                if tid in healthy_embed_ids:
                    await self._delete_archived_tweet(tid, guild_id)
                elif await self._probe_tweet_url_status(full_url) == "alive":
                    await self._delete_archived_tweet(tid, guild_id)

            await asyncio.gather(*(_maybe_prune(m.group(0), m.group(2)) for m in remaining_matches))
        except Exception as e:
            print(f"[tweet archive verify] Unexpected error: {e}")
        finally:
            self._tweet_watch_ids.discard(sent_msg.id)
            self._tweet_edit_locks.pop(sent_msg.id, None)

    def _inspect_raw_external_msg(self, raw: dict, info: dict) -> tuple[bool, bool]:
        """
        Inspects a raw Discord message dict (supports Embeds, Attachments, AND Components V2).
        Returns (has_rendered, is_dead).
        """
        raw_embeds = raw.get("embeds") or []
        raw_attach = raw.get("attachments") or []
        raw_comps = raw.get("components") or []
        content_lower = (raw.get("content") or "").lower()

        embeds = [discord.Embed.from_dict(e) for e in raw_embeds]
        comp_text, comp_has_media = _extract_raw_component_info(raw_comps)

        has_rendered = bool(embeds or raw_attach or raw_comps)

        is_dead_embed = any(_is_embed_dead_tweet(e) for e in embeds)
        is_dead_comp = False
        if raw_comps and comp_text:
            if comp_has_media:
                is_dead_comp = any(kw in comp_text for kw in DEAD_TWEET_KEYWORDS)
            else:
                is_dead_comp = any(
                    kw in comp_text
                    for kw in (*DEAD_TWEET_KEYWORDS, "not found", "couldn't", "could not", "unavailable", "❌")
                )

        is_dead_keto_text = (
            info.get("is_keto_reply")
            and not embeds
            and not raw_comps
            and bool(content_lower)
            and any(
                kw in content_lower
                for kw in (*DEAD_TWEET_KEYWORDS, "not found", "couldn't", "could not", "unavailable", "❌")
            )
        )

        return has_rendered, (is_dead_embed or is_dead_comp or is_dead_keto_text)

    async def _handle_external_dead_tweet_raw(self, watched_id: int, raw: dict, info: dict) -> bool:
        """
        Handles a dead tweet on Keto's reply or a user's single-link message using raw JSON
        (works for legacy Embeds AND Components V2).
        Returns True if the dead tweet archive was triggered & posted.
        """
        tweet_id = info.get("tweet_id")
        if not tweet_id:
            return False

        _, is_dead = self._inspect_raw_external_msg(raw, info)
        if not is_dead:
            return False

        archive_url = await self._get_archived_tweet_url(tweet_id)
        if not archive_url:
            return False

        if self._external_dead_tweet_watch.pop(watched_id, None) is None:
            return True

        channel = self._get_messageable(info["channel_id"])
        try:
            original_msg = await channel.fetch_message(info["original_id"])
        except (discord.NotFound, discord.HTTPException):
            return True

        if info["is_keto_reply"]:
            try:
                await self.http.delete_message(info["channel_id"], watched_id)
                print(f"[tweet archive] Deleted Keto's dead-tweet reply {watched_id}")
            except (discord.Forbidden, discord.HTTPException):
                pass

        has_blur_role = any(r.id == BLUR_ROLE_ID for r in original_msg.role_mentions)
        orig_link_matches = extract_link_matches(original_msg.content)
        is_orig_spoilered = any(
            _is_link_spoilered(original_msg.content, m)
            for u, m in orig_link_matches
            if extract_tweet_id(u) == tweet_id
        )
        should_blur = has_blur_role or is_orig_spoilered
        display_url = f"{format_masked_link(1, archive_url, spoiler=should_blur)} (Archived)"

        sent = await original_msg.reply(
            content=f"-# {display_url}",
            allowed_mentions=discord.AllowedMentions.none(),
            mention_author=False,
            silent=info.get("is_test", False),
        )
        print(
            f"[tweet archive][KEEP] Posted archive fallback {archive_url} "
            f"for dead tweet #{tweet_id} (saved copy kept for 90-day TTL)"
        )
        self._issue_suppression_token(original_msg, source="relay", reply_id=sent.id)
        return True

    async def _verify_external_dead_tweet(self, watched_id: int):
        try:
            info = self._external_dead_tweet_watch.get(watched_id)
            if not info:
                return

            raw: dict | None = None
            has_rendered = False
            is_dead = False

            for delay in (4.0, 4.0):
                await asyncio.sleep(delay)
                if watched_id not in self._external_dead_tweet_watch:
                    return
                try:
                    raw = await self.http.get_message(info["channel_id"], watched_id)
                except discord.NotFound:
                    print(f"[tweet archive][GONE] watched={watched_id} tweet=#{info['tweet_id']} deleted before verify")
                    return
                except discord.HTTPException as e:
                    print(f"[tweet archive][ERR] fetch watched={watched_id}: HTTP {e.status}: {e}")
                    continue

                if await self._handle_external_dead_tweet_raw(watched_id, raw, info):
                    return

                has_rendered, is_dead = self._inspect_raw_external_msg(raw, info)
                if has_rendered:
                    break

            embeds_n = len(raw.get("embeds") or []) if raw else 0
            attach_n = len(raw.get("attachments") or []) if raw else 0
            comp_n = len(raw.get("components") or []) if raw else 0

            print(
                f"[tweet archive][CHECK] tweet=#{info['tweet_id']} watched={watched_id} "
                f"embeds={embeds_n} attach={attach_n} comp={comp_n} dead={is_dead} "
                f"test={info.get('is_test')} guild={info.get('guild_id')}"
            )

            if (
                has_rendered
                and not is_dead
                and not info.get("is_test")
                and info.get("guild_id") == ARCHIVE_PRUNE_GUILD_ID
            ):
                await self._delete_archived_tweet(info["tweet_id"], info["guild_id"], log_miss=True)
        except Exception as e:
            print(f"[tweet archive external] Error: {e}")
        finally:
            self._external_dead_tweet_watch.pop(watched_id, None)