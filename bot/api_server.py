import asyncio
import os
import secrets

from aiohttp import web
import discord

from .config import (
    BLACKLIST_RE,
    BLUR_EMOJIS,
    BOY_EMOJIS,
    BOY_LOVER_ROLE_ID,
    EMOJI_TRAIT_MAP,
    GM_CHANNEL_MAP,
    GM_DEFAULT_CHANNEL_ID,
    GM_EMOJI_TAG_MAP,
    GM_MEDIA_ANIME_TAGS,
    GM_MEDIA_ROLE_MAP,
    GM_NAME_ROLE_MAP,
    GM_NAME_USER_MAP,
    GM_OWNER_USER_ID,
)
from .utils import _normalize_emoji, build_batch_reply_chunks, format_masked_link


class ApiServerMixin:
    async def start_api_server(self):
        port_str = os.getenv("PORT", "8080").strip()
        try:
            port = int(port_str)
        except ValueError:
            port = 8080

        app = web.Application()
        app.router.add_get("/health", self._api_health)
        app.router.add_options("/batch", self._api_options)
        app.router.add_post("/batch", self._api_batch)

        runner = web.AppRunner(app)
        await runner.setup()
        try:
            site = web.TCPSite(runner, "0.0.0.0", port)
            await site.start()
            self._web_runner = runner
            print(f"[api] Listening on 0.0.0.0:{port}")
        except OSError as e:
            await runner.cleanup()
            print(f"[api] Failed to bind port {port}: {e}")

    async def stop_api_server(self):
        runner = getattr(self, "_web_runner", None)
        if runner is not None:
            await runner.cleanup()
            self._web_runner = None

    def _cors_headers(self) -> dict[str, str]:
        return {
            "Access-Control-Allow-Origin": "*",
            "Access-Control-Allow-Headers": "Authorization, Content-Type",
            "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
        }

    async def _api_options(self, request: web.Request) -> web.Response:
        return web.Response(status=204, headers=self._cors_headers())

    async def _api_health(self, request: web.Request) -> web.Response:
        return web.json_response({"ok": True, "ready": self.is_ready()}, headers=self._cors_headers())

    def _pick_gm_channel_id(self, norm_tags: list[str]) -> int:
        # 1) Explicit channel tag always overrides defaults
        for tag in norm_tags:
            if tag in GM_CHANNEL_MAP:
                return GM_CHANNEL_MAP[tag]
        # 2) mono defaults to anime
        if any(tag in GM_MEDIA_ANIME_TAGS for tag in norm_tags):
            return GM_CHANNEL_MAP["anime"]
        # 3) Any other media tag defaults to game
        if any(tag in GM_MEDIA_ROLE_MAP for tag in norm_tags):
            return GM_CHANNEL_MAP["game"]
        # 4) Fallback default
        return GM_DEFAULT_CHANNEL_ID

    async def _resolve_gm_mentions(
        self, norm_tags: list[str], guild: discord.Guild
    ) -> tuple[list[str], list[str], list[str], list[int], list[int]]:
        """
        Returns (emojis, direct_mentions, emoji_mentions, ping_user_ids, ping_role_ids).
        direct_mentions go inline before [[1]]; emoji_mentions go spoilered below.
        """
        direct_user_ids: list[int] = []
        direct_role_ids: list[int] = []
        seen_users: set[int] = set()
        seen_roles: set[int] = set()

        for tag in norm_tags:
            uid = GM_NAME_USER_MAP.get(tag)
            if uid and uid not in seen_users:
                seen_users.add(uid)
                direct_user_ids.append(uid)

            m_rid = GM_MEDIA_ROLE_MAP.get(tag)
            if m_rid and m_rid not in seen_roles:
                seen_roles.add(m_rid)
                direct_role_ids.append(m_rid)

            n_rid = GM_NAME_ROLE_MAP.get(tag)
            if n_rid and n_rid not in seen_roles:
                seen_roles.add(n_rid)
                direct_role_ids.append(n_rid)

        direct_mentions: list[str] = [f"<@{uid}>" for uid in direct_user_ids]
        direct_mentions.extend(f"<@&{rid}>" for rid in direct_role_ids)

        ping_user_ids: list[int] = list(direct_user_ids)
        ping_role_ids: list[int] = list(direct_role_ids)

        # Skip poster in !t matching (unless explicitly listed in name tags above)
        skip_users: set[int] = set(seen_users)
        skip_users.add(GM_OWNER_USER_ID)

        emojis: list[str] = list(dict.fromkeys(GM_EMOJI_TAG_MAP[tag] for tag in norm_tags if tag in GM_EMOJI_TAG_MAP))
        emoji_mentions: list[str] = []

        if emojis:
            norm_text = _normalize_emoji(" ".join(emojis))
            is_boy_post = any(_normalize_emoji(e) in norm_text for e in BOY_EMOJIS)
            matched_trait_ids = {
                role_id
                for emoji, role_id in EMOJI_TRAIT_MAP.items()
                if _normalize_emoji(emoji) in norm_text
            }
            if matched_trait_ids or is_boy_post:
                if not guild.chunked:
                    await guild.chunk(cache=True)
                used_emojis = {
                    _normalize_emoji(e)
                    for e in (*EMOJI_TRAIT_MAP.keys(), *BOY_EMOJIS)
                    if _normalize_emoji(e) in norm_text
                }
                for member in guild.members:
                    if member.bot or member.id in skip_users:
                        continue
                    bl_matches = BLACKLIST_RE.findall(member.display_name)
                    if bl_matches:
                        bl_text = _normalize_emoji("".join(bl_matches))
                        if any(e in bl_text for e in used_emojis):
                            continue
                    member_role_ids = {r.id for r in member.roles}
                    if member_role_ids & seen_roles:
                        continue
                    if is_boy_post:
                        if BOY_LOVER_ROLE_ID not in member_role_ids:
                            continue
                    elif matched_trait_ids and not (member_role_ids & matched_trait_ids):
                        continue
                    skip_users.add(member.id)
                    ping_user_ids.append(member.id)
                    emoji_mentions.append(member.mention)

        return emojis, direct_mentions, emoji_mentions, ping_user_ids, ping_role_ids

    async def _api_batch(self, request: web.Request) -> web.Response:
        secret = os.getenv("RELAY_API_SECRET", "").strip()
        if not secret:
            return web.json_response(
                {"ok": False, "error": "RELAY_API_SECRET is not configured"},
                status=503,
                headers=self._cors_headers(),
            )

        auth = request.headers.get("Authorization", "")
        expected = f"Bearer {secret}"
        if not secrets.compare_digest(auth, expected):
            return web.json_response(
                {"ok": False, "error": "Unauthorized"},
                status=401,
                headers=self._cors_headers(),
            )

        if not self.is_ready():
            return web.json_response(
                {"ok": False, "error": "Bot not ready yet"},
                status=503,
                headers=self._cors_headers(),
            )

        try:
            payload = await request.json()
        except Exception:
            return web.json_response(
                {"ok": False, "error": "Invalid JSON body"},
                status=400,
                headers=self._cors_headers(),
            )

        raw_links = payload.get("links") or []
        raw_tags = payload.get("tags") or []
        if not isinstance(raw_links, list) or not isinstance(raw_tags, list):
            return web.json_response(
                {"ok": False, "error": "'links' and 'tags' must be arrays"},
                status=400,
                headers=self._cors_headers(),
            )

        links = [
            str(u).strip()
            for u in raw_links
            if isinstance(u, str) and str(u).strip().startswith(("http://", "https://"))
        ]
        if not links:
            return web.json_response(
                {"ok": False, "error": "No valid links provided"},
                status=400,
                headers=self._cors_headers(),
            )

        norm_tags = [str(t).strip().lower() for t in raw_tags if isinstance(t, str) and str(t).strip()]
        channel_id = self._pick_gm_channel_id(norm_tags)

        try:
            channel = self.get_channel(channel_id) or await self.fetch_channel(channel_id)
        except Exception as e:
            return web.json_response(
                {"ok": False, "error": f"Channel {channel_id} not found: {e}"},
                status=404,
                headers=self._cors_headers(),
            )

        if not isinstance(channel, (discord.TextChannel, discord.Thread, discord.VoiceChannel)):
            return web.json_response(
                {"ok": False, "error": "Target channel is not messageable"},
                status=400,
                headers=self._cors_headers(),
            )

        fixed_urls, (emojis, direct_mentions, emoji_mentions, ping_user_ids, ping_role_ids) = await asyncio.gather(
            asyncio.gather(*(self.fix_any_link(url) for url in links)),
            self._resolve_gm_mentions(norm_tags, channel.guild),
        )

        header_parts: list[str] = [f"<@{GM_OWNER_USER_ID}>"]
        if emojis or direct_mentions:
            header_parts.append("ping")
        if emojis:
            header_parts.append("!t " + " ".join(emojis))
        header_parts.extend(direct_mentions)

        norm_emoji_text = _normalize_emoji(" ".join(emojis))
        should_blur = any(_normalize_emoji(e) in norm_emoji_text for e in BLUR_EMOJIS)
        link_items = [format_masked_link(idx, fixed_url, spoiler=should_blur) for idx, fixed_url in enumerate(fixed_urls, start=1)]
        line_items = [*header_parts, *link_items]
        chunks = build_batch_reply_chunks(line_items, emoji_mentions, sep=" ", line_prefix="-# ")

        allowed = discord.AllowedMentions(
            users=[discord.Object(id=uid) for uid in ping_user_ids[:100]] if ping_user_ids else False,
            roles=[discord.Object(id=rid) for rid in ping_role_ids[:100]] if ping_role_ids else False,
            everyone=False,
        )
        first_msg_id: int | None = None
        total_mentions = len(direct_mentions) + len(emoji_mentions)
        try:
            for chunk in chunks:
                sent_msg = await channel.send(content=chunk, allowed_mentions=allowed)
                if first_msg_id is None:
                    first_msg_id = sent_msg.id
                self._schedule_tnktok_check(sent_msg)
                self._schedule_dead_tweet_check(sent_msg, is_test=False)
        except discord.HTTPException as e:
            print(f"[api] Failed to send batch to {channel_id}: HTTP {e.status}: {e}")
            return web.json_response(
                {"ok": False, "error": f"Discord send failed: HTTP {e.status}"},
                status=502,
                headers=self._cors_headers(),
            )

        print(
            f"[api] Posted batch ({len(links)} links, {total_mentions} mentions) "
            f"to #{getattr(channel, 'name', channel_id)} tags={norm_tags}"
        )
        return web.json_response(
            {
                "ok": True,
                "channel_id": str(channel_id),
                "message_id": str(first_msg_id) if first_msg_id else None,
                "link_count": len(links),
                "mention_count": total_mentions,
            },
            headers=self._cors_headers(),
        )
