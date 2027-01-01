import asyncio
import os
import re

import aiohttp
import discord
from discord import Message, app_commands

from .api_server import ApiServerMixin
from .config import (
    ARCHIVE_PRUNE_GUILD_ID,
    BLUR_ROLE_ID,
    PRUNE_ROLE_ID,
    RAW_SOCIAL_LINK_RE,
    RAW_TWEET_URL_RE,
    SOCIAL_LINK_RE,
    TWEET_FIXER_URL_RE,
    TWEET_URL_RE,
)
from .emoji_tags import get_emoji_tag_members, handle_emoji_tags
from .media_services import MediaServicesMixin
from .roles_ui import CommandsMenuView, MainRoleMenuView
from .suppression import SuppressionMixin, SuppressionToken
from .tweet_archive import TweetArchiveMixin
from .twitter_fixer import (
    SmallThumbnail,
    TweetData,
    TwitterFixerMixin,
    _has_translatable_text,
    _is_tweet_fully_english,
)
from .utils import (
    _is_link_spoilered,
    all_social_links_spoilered,
    build_batch_reply_chunks,
    extract_gelbooru_post_id,
    extract_link_matches,
    extract_links,
    extract_tweet_id,
    fix_social_links,
    format_masked_link,
    has_blur_emoji,
    is_problem_child,
)


class MyClient(
    ApiServerMixin,
    SuppressionMixin,
    TweetArchiveMixin,
    MediaServicesMixin,
    TwitterFixerMixin,
    discord.Client,
):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.action_lock = asyncio.Lock()
        self.http_session: aiohttp.ClientSession | None = None
        self._tnktok_edit_locks: dict[int, asyncio.Lock] = {}
        self._tnktok_watch_ids: set[int] = set()
        self._tweet_edit_locks: dict[int, asyncio.Lock] = {}
        self._tweet_watch_ids: set[int] = set()
        self._external_dead_tweet_watch: dict[int, dict] = {}
        self._gelbooru_cache: dict[str, tuple[str, float]] = {}
        self._tweet_cache: dict[str, tuple[TweetData, float]] = {}
        self._translation_cache: dict[str, tuple[dict[str, str], float]] = {}
        self._pending_translation_msg_ids: set[int] = set()
        self._suppression_tokens: dict[int, SuppressionToken] = {}
        self._web_runner = None

        self.tree = app_commands.CommandTree(self)
        self._register_app_commands()

    async def _get_emoji_tag_members_ref(
        self, message: Message, include_author: bool = False
    ) -> list[discord.Member]:
        return await get_emoji_tag_members(message, include_author=include_author)

    def _register_app_commands(self):
        @self.tree.command(
            name="prune",
            description="Prune a Twitter/X link from KV storage immediately.",
        )
        @app_commands.describe(link="The Twitter/X link (or /t/<id> archive link) to prune")
        @app_commands.guild_only()
        @app_commands.checks.has_role(PRUNE_ROLE_ID)
        async def prune_command(interaction: discord.Interaction, link: str):
            cleaned = link.strip("<> \t\n")
            tweet_id = extract_tweet_id(cleaned)
            if not tweet_id:
                m = re.search(r'/t/(\d+)(?:[/?#]|$)', cleaned)
                if m:
                    tweet_id = m.group(1)

            if not tweet_id:
                await interaction.response.send_message(
                    "❌ Please provide a valid Twitter/X link (e.g. `https://x.com/user/status/123456`).",
                    ephemeral=True,
                )
                return

            await interaction.response.defer(ephemeral=True)
            _, result_msg = await self.prune_archived_tweet(tweet_id)
            await interaction.followup.send(result_msg, ephemeral=True)

        @prune_command.error
        async def prune_command_error(
            interaction: discord.Interaction, error: app_commands.AppCommandError
        ):
            if isinstance(error, app_commands.MissingRole):
                msg = "❌ You don't have the required role to use `/prune`."
            elif isinstance(error, app_commands.NoPrivateMessage):
                msg = "❌ This command can only be used inside a server."
            else:
                msg = f"❌ An error occurred: {error}"

            if interaction.response.is_done():
                await interaction.followup.send(msg, ephemeral=True)
            else:
                await interaction.response.send_message(msg, ephemeral=True)

    async def setup_hook(self):
        connector = aiohttp.TCPConnector(limit=30, ttl_dns_cache=300)
        self.http_session = aiohttp.ClientSession(
            connector=connector,
            timeout=aiohttp.ClientTimeout(total=20),
        )
        # Keeps !roles and !commands buttons working across bot restarts
        self.add_view(MainRoleMenuView())
        self.add_view(CommandsMenuView())
        await self.start_api_server()
        try:
            synced = await self.tree.sync()
            print(f"Synced {len(synced)} slash command(s).")
        except discord.HTTPException as e:
            print(f"Failed to sync slash commands: {e}")

    async def close(self):
        await self.stop_api_server()
        if self.http_session and not self.http_session.closed:
            await self.http_session.close()
        await super().close()

    async def on_ready(self):
        print(f'Logged in as {self.user} (ID: {self.user.id})')  # type: ignore
        print('------')

    async def on_interaction(self, interaction: discord.Interaction):
        if interaction.type == discord.InteractionType.component:
            custom_id = (interaction.data or {}).get("custom_id", "")
            if custom_id.startswith(("twpg:", "twqpg:")):
                await self.handle_twitter_page_interaction(interaction)
            elif custom_id.startswith("twtr:"):
                await self.handle_twitter_translate_interaction(interaction)

    async def on_raw_message_edit(self, payload: discord.RawMessageUpdateEvent):
        """
        Handles MESSAGE_UPDATE events even with max_messages=None (disabled message cache):
        1) Immediately re-suppresses embeds on any tracked SuppressionToken.
        2) Immediately swaps dead Twitter embeds on user fixer / !u links (incl. Components V2).
        3) Immediately swaps 18+ blocked tnktok & dead Twitter embeds on bot replies.
        """
        msg_id = payload.message_id
        data = payload.data
        raw_embeds = data.get("embeds")
        raw_comps = data.get("components")

        # 0) Apply !en / !m edited into an already-sent tweet/Gelbooru->tweet message
        if isinstance(data.get("content"), str):
            asyncio.create_task(self.handle_original_tweet_message_edit(msg_id, data["content"]))

        # 1) Suppression token recovery
        token = self._suppression_tokens.get(msg_id)
        if token is not None:
            raw_flags = data.get("flags")
            flag_suppressed = bool(raw_flags & 4) if isinstance(raw_flags, int) else None
            embeds_count = len(raw_embeds) if isinstance(raw_embeds, list) else 0

            if embeds_count > 0 or flag_suppressed is False:
                await self._handle_raw_suppress_event(token, embeds_count, flag_suppressed)
            return

        if not raw_embeds and not raw_comps:
            return

        # 2) External dead tweet watch (user single fixer / !u link)
        ext_info = self._external_dead_tweet_watch.get(msg_id)
        if ext_info is not None:
            await self._handle_external_dead_tweet_raw(msg_id, data, ext_info)
            return

        # 3) Bot tnktok 18+ & dead-tweet embed checks
        if raw_embeds and (msg_id in self._tnktok_watch_ids or msg_id in self._tweet_watch_ids):
            try:
                ch = self._get_messageable(payload.channel_id)
                fresh_msg = await ch.fetch_message(msg_id)
                if msg_id in self._tnktok_watch_ids:
                    await self._check_msg_embeds_for_tnktok(fresh_msg)
                if msg_id in self._tweet_watch_ids:
                    await self._replace_dead_tweets_in_bot_msg(fresh_msg)
            except (discord.NotFound, discord.HTTPException):
                pass

    # ------------------------------------------
    # LINK & COMMAND HANDLERS
    # ------------------------------------------
    async def handle_relay_command(self, message: Message, is_test: bool = False):
        if not message.reference or not message.reference.message_id:
            await message.reply(
                "You must use this command as a reply to the message you want to relay.",
                silent=is_test,
            )
            return

        try:
            replied_message = await message.channel.fetch_message(message.reference.message_id)
        except discord.NotFound:
            await message.reply("Could not find the original replied message.", silent=is_test)
            return

        target_thread_id_str = os.getenv('TARGET_THREAD_ID')
        if not target_thread_id_str:
            await message.reply("Target Thread ID is not configured in the bot's `.env` file.", silent=is_test)
            return

        try:
            target_thread = self.get_channel(int(target_thread_id_str))
            if not target_thread:
                target_thread = await self.fetch_channel(int(target_thread_id_str))
        except Exception as e:
            await message.reply(f"Could not find the target thread. Error: {e}", silent=is_test)
            return

        if not isinstance(target_thread, (discord.TextChannel, discord.Thread, discord.VoiceChannel)):
            await message.reply(
                "The target channel is not a text channel or thread that I can send messages to.",
                silent=is_test,
            )
            return

        content = replied_message.content
        attachments = replied_message.attachments

        if not content and not attachments:
            await message.reply("The replied message has no text or attachments to relay.", silent=is_test)
            return

        guild_limit = getattr(target_thread.guild, "filesize_limit", 10 * 1024 * 1024)
        max_total_bytes = max(guild_limit - 256 * 1024, 1024 * 1024)

        direct_atts: list[discord.Attachment] = []
        kv_atts: list[discord.Attachment] = []
        running_bytes = 0

        for att in attachments:
            if len(direct_atts) < 10 and att.size <= guild_limit and (running_bytes + att.size) <= max_total_bytes:
                direct_atts.append(att)
                running_bytes += att.size
            else:
                kv_atts.append(att)

        async def _prepare_direct_files() -> list[discord.File]:
            if not direct_atts:
                return []
            results = await asyncio.gather(
                *(att.to_file(spoiler=att.is_spoiler()) for att in direct_atts),
                return_exceptions=True,
            )
            files: list[discord.File] = []
            for att, res in zip(direct_atts, results):
                if isinstance(res, discord.File):
                    files.append(res)
                else:
                    kv_atts.append(att)
            return files

        async def _upload_kv_attachments(atts: list[discord.Attachment]) -> list[str]:
            if not atts:
                return []
            uploaded = await asyncio.gather(
                *(self.upload_attachment_to_worker(att) for att in atts)
            )
            lines: list[str] = []
            for att, kv_url in zip(atts, uploaded):
                if kv_url:
                    link_txt = f"📎 [{att.filename}]({kv_url})"
                    lines.append(f"||{link_txt}||" if att.is_spoiler() else link_txt)
                else:
                    lines.append(f"*(+ attachment `{att.filename}` — click jump link above to view)*")
            return lines

        async def _collect_extra_mentions() -> list[str]:
            seen_ids: set[int] = set()
            extra: list[str] = []

            def _in_text(uid: int) -> bool:
                return f"<@{uid}>" in content or f"<@!{uid}>" in content

            for user in replied_message.mentions:
                if user.bot:
                    continue
                if user.id not in seen_ids and not _in_text(user.id):
                    seen_ids.add(user.id)
                    extra.append(user.mention)

            async with self.action_lock:
                tag_members = await get_emoji_tag_members(replied_message)
            for member in tag_members:
                if member.id not in seen_ids and not _in_text(member.id):
                    seen_ids.add(member.id)
                    extra.append(member.mention)

            return extra

        async with message.channel.typing():
            discord_files, extra_mentions = await asyncio.gather(
                _prepare_direct_files(),
                _collect_extra_mentions(),
            )
            kv_lines = await _upload_kv_attachments(kv_atts)

        jump_link = f"➡️ **[Jump to original message]({replied_message.jump_url})**"
        header = f"**Relayed from {replied_message.author.display_name}:**\n{jump_link}"

        body_parts: list[str] = []
        if content:
            body_parts.append(content)
        if kv_lines:
            body_parts.extend(kv_lines)

        base_text = f"{header}\n\n" + "\n".join(body_parts) if body_parts else header
        chunks = build_batch_reply_chunks([base_text], extra_mentions)

        allowed_mentions = discord.AllowedMentions(everyone=False, users=True, roles=True)

        try:
            for i, chunk in enumerate(chunks):
                await target_thread.send(
                    content=chunk,
                    files=discord_files if i == 0 and discord_files else discord.utils.MISSING,
                    allowed_mentions=allowed_mentions,
                    silent=True,
                )
            await message.add_reaction("✅")
        except discord.HTTPException as e:
            if e.status == 413 and direct_atts:
                fallback_lines = await _upload_kv_attachments(direct_atts + kv_atts)
                fallback_parts = ([content] if content else []) + fallback_lines
                fallback_text = f"{header}\n\n" + "\n".join(fallback_parts) if fallback_parts else header
                for chunk in build_batch_reply_chunks([fallback_text], extra_mentions):
                    await target_thread.send(
                        content=chunk,
                        allowed_mentions=allowed_mentions,
                        silent=True,
                    )
                await message.add_reaction("✅")
            else:
                await message.reply(f"An error occurred while relaying: {e}", silent=is_test)
        except discord.Forbidden:
            await message.reply(
                "I do not have permission to send messages in that target thread.",
                silent=is_test,
            )
        except Exception as e:
            await message.reply(f"An error occurred while relaying: {e}", silent=is_test)

    async def handle_batch_pick_reply(self, message: Message, is_test: bool = False):
        """Handles replies like '!1' or '!1 !3' to either the OG batch message or the bot's batch reply."""
        if not message.reference or not message.reference.message_id:
            return

        raw_picks = re.findall(r'(?<!\S)!([1-9]\d*)\b', message.content)
        if not raw_picks:
            return

        indices = list(dict.fromkeys(int(n) for n in raw_picks))

        try:
            replied_msg = await message.channel.fetch_message(message.reference.message_id)
        except (discord.NotFound, discord.HTTPException):
            return

        link_matches = extract_link_matches(replied_msg.content)
        if not link_matches:
            return

        if any(idx > len(link_matches) for idx in indices):
            await message.reply(
                f"\u274c Only **{len(link_matches)}** link(s) found in that message.",
                delete_after=5,
                mention_author=False,
                silent=is_test,
            )
            return

        picked = [(idx, *link_matches[idx - 1]) for idx in indices]
        has_gelbooru = any(extract_gelbooru_post_id(url) for _, url, _ in picked)

        if has_gelbooru:
            async with message.channel.typing():
                fixed_links = await asyncio.gather(*(self.fix_any_link(url) for _, url, _ in picked))
        else:
            fixed_links = await asyncio.gather(*(self.fix_any_link(url) for _, url, _ in picked))

        has_blur_role = any(r.id == BLUR_ROLE_ID for r in replied_msg.role_mentions) or has_blur_emoji(replied_msg.content) or is_problem_child(replied_msg.author) or is_problem_child(message.author)
        display_links: list[str] = []
        for (idx, _, url_match), fixed_link in zip(picked, fixed_links):
            is_blurred = has_blur_role or _is_link_spoilered(replied_msg.content, url_match)
            display_links.append(format_masked_link(idx, fixed_link, spoiler=is_blurred))

        chunks = build_batch_reply_chunks(display_links, [], sep=" ", line_prefix="-# ")
        for chunk in chunks:
            sent_msg = await message.reply(
                content=chunk,
                allowed_mentions=discord.AllowedMentions.none(),
                mention_author=False,
                silent=is_test,
            )
            self._schedule_tnktok_check(sent_msg)
            self._schedule_dead_tweet_check(sent_msg, is_test=is_test)

    async def handle_batch_links_message(self, message: Message, is_test: bool = False):
        """
        Suppresses embeds on messages with 2+ links (via logged SuppressionToken),
        reposts all fixed links in order as compact [1] [2] [3] on one line,
        and fuses !t pings on a subscript line below.
        """
        link_matches = extract_link_matches(message.content)
        if len(link_matches) < 2:
            return

        has_blur_role = any(r.id == BLUR_ROLE_ID for r in message.role_mentions) or has_blur_emoji(message.content) or is_problem_child(message.author)
        has_gelbooru = any(extract_gelbooru_post_id(url) for url, _ in link_matches)

        async def _get_pings():
            async with self.action_lock:
                return await get_emoji_tag_members(message, include_author=is_test)

        async def _fix_all():
            if has_gelbooru:
                return await asyncio.gather(*(self.fix_any_link(url) for url, _ in link_matches))
            return [fix_social_links(url) for url, _ in link_matches]

        if has_gelbooru:
            async with message.channel.typing():
                fixed_urls, members_to_ping = await asyncio.gather(_fix_all(), _get_pings())
        else:
            fixed_urls, members_to_ping = await asyncio.gather(_fix_all(), _get_pings())

        link_items: list[str] = []
        for idx, (fixed_url, (_, url_match)) in enumerate(zip(fixed_urls, link_matches), start=1):
            should_blur = has_blur_role or _is_link_spoilered(message.content, url_match)
            link_items.append(format_masked_link(idx, fixed_url, spoiler=should_blur))

        mentions = [m.mention for m in members_to_ping]
        chunks = build_batch_reply_chunks(link_items, mentions, sep=" ", line_prefix="-# ")

        allowed = (
            discord.AllowedMentions.none()
            if is_test
            else discord.AllowedMentions(users=True, roles=False, everyone=False)
        )
        first_reply_id: int | None = None
        for chunk in chunks:
            sent_msg = await message.reply(
                content=chunk,
                allowed_mentions=allowed,
                mention_author=False,
                silent=is_test,
            )
            if first_reply_id is None:
                first_reply_id = sent_msg.id
            self._schedule_tnktok_check(sent_msg)
            self._schedule_dead_tweet_check(sent_msg, is_test=is_test)

        self._issue_suppression_token(message, source="relay", reply_id=first_reply_id)

    async def handle_single_gelbooru_message(self, message: Message, is_test: bool = False):
        """
        1) Fetches Gelbooru metadata once (source + bad_* metadata tags).
        2) If source is valid, not flagged bad_*, and verified alive with media:
           - Twitter/X source -> sends native Components V2 tweet card (supports !m, !en, !t, blur)
           - TikTok/IG/Reddit source -> sends verified fixed social link
        3) Otherwise (dead, suspended, Mastodon/niche/Pixiv, bad_* tag, or error):
           - Seamlessly falls back to the Gelbooru Cloudflare KV embed card.
        """
        link_matches = extract_link_matches(message.content)
        if len(link_matches) != 1:
            return

        url, url_match = link_matches[0]
        post_id = extract_gelbooru_post_id(url)
        if not post_id:
            return

        has_blur_role = any(r.id == BLUR_ROLE_ID for r in message.role_mentions) or has_blur_emoji(message.content) or is_problem_child(message.author)
        should_blur = has_blur_role or _is_link_spoilered(message.content, url_match)
        merge_mode = bool(re.search(r'(?:^|\s)!m(?:\s|$)', message.content, re.IGNORECASE))
        pre_translate = bool(re.search(r'(?:^|\s)!en(?:\s|$)', message.content, re.IGNORECASE))
        allowed = (
            discord.AllowedMentions.none()
            if is_test
            else discord.AllowedMentions(users=True, roles=False, everyone=False)
        )
        guild_limit = getattr(message.guild, "filesize_limit", 10 * 1024 * 1024)

        async def _get_pings():
            async with self.action_lock:
                return await get_emoji_tag_members(message, include_author=is_test)

        async with message.channel.typing():
            meta, members_to_ping = await asyncio.gather(
                self.fetch_gelbooru_metadata(post_id),
                _get_pings(),
            )
            mentions = [m.mention for m in members_to_ping]

            raw_source = (meta.get("source") or "").strip()
            src_links = extract_links(raw_source) if raw_source else []
            source_url = src_links[0] if src_links else ""
            bad_source = bool(meta.get("has_bad_source_tag"))

            if source_url and not bad_source:
                # Case A: Twitter/X source -> verify live AND has media, then render Components V2 card
                tw_match = TWEET_URL_RE.search(source_url)
                if tw_match:
                    tweet_id = tw_match.group(2)
                    tweet_data = await self.fetch_tweet(tweet_id)
                    if tweet_data is not None and tweet_data.media:
                        needs_translation = pre_translate and _has_translatable_text(tweet_data)
                        already_english = needs_translation and _is_tweet_fully_english(tweet_data)
                        needs_gemini = needs_translation and not already_english
                        cached_tr = self._get_cached_translation(tweet_id) if needs_gemini else None
                        pending_now = needs_gemini and cached_tr is None

                        view, files, overflow_mentions = await self.build_tweet_layout_view(
                            tweet=tweet_data,
                            page=0,
                            spoiler=should_blur,
                            guild_filesize_limit=guild_limit,
                            mentions=mentions,
                            merge_images=merge_mode,
                            pre_translated=(cached_tr is not None),
                            translation=cached_tr,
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
                            print(f"[gelbooru->source] Used live tweet #{tweet_id} for Gelbooru #{post_id}")
                            self._record_twitter_reply(
                                orig_msg_id=message.id,
                                reply_msg_id=sent_msg.id,
                                channel_id=sent_msg.channel.id,
                                tweet_id=tweet_id,
                                spoiler=should_blur,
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
                                spoiler=should_blur,
                                guild_limit=guild_limit,
                                merge_mode=merge_mode,
                                pre_translated=pre_translate,
                            )
                            self._issue_suppression_token(message, source="relay", reply_id=sent_msg.id)
                            if not is_test and message.guild and message.guild.id == ARCHIVE_PRUNE_GUILD_ID:
                                asyncio.create_task(self._delete_archived_tweet(tweet_id, message.guild.id))
                            if pending_now:
                                asyncio.create_task(
                                    self._finish_pre_translation(
                                        sent_msg=sent_msg,
                                        tweet_data=tweet_data,
                                        spoiler=should_blur,
                                        guild_limit=guild_limit,
                                        merge_mode=merge_mode,
                                    )
                                )
                            return
                        except discord.HTTPException as e:
                            print(f"[gelbooru->source] Tweet card send failed ({e.status}), falling back to Gelbooru")
                    else:
                        print(f"[gelbooru->source] Tweet #{tweet_id} dead or no media; falling back to Gelbooru #{post_id}")

                # Case B: Other supported social sites (TikTok/IG/Reddit) -> probe before using
                elif SOCIAL_LINK_RE.search(source_url):
                    fixed_source = fix_social_links(source_url)
                    if await self._probe_embeddable_social_url(fixed_source):
                        display_url = format_masked_link(1, fixed_source, spoiler=should_blur)
                        chunks = build_batch_reply_chunks([display_url], mentions, line_prefix="-# ")
                        first_reply_id: int | None = None
                        for chunk in chunks:
                            sent_msg = await message.reply(
                                content=chunk,
                                allowed_mentions=allowed,
                                mention_author=False,
                                silent=is_test,
                            )
                            if first_reply_id is None:
                                first_reply_id = sent_msg.id
                            self._schedule_tnktok_check(sent_msg)
                        print(f"[gelbooru->source] Used verified social source for Gelbooru #{post_id}: {fixed_source}")
                        self._issue_suppression_token(message, source="relay", reply_id=first_reply_id)
                        return
                    else:
                        print(f"[gelbooru->source] Social source unembeddable; falling back to Gelbooru #{post_id}")
            elif bad_source:
                print(f"[gelbooru->source] Skipped source for Gelbooru #{post_id} (bad_* tag)")

            # Fallback: existing Gelbooru KV embed card (reuses already-fetched metadata!)
            fixed_url = await self.fix_gelbooru_link(url, prefetched=meta)

        if fixed_url == url:
            await message.reply(
                f"❌ Could not create embed card for Gelbooru post `#{post_id}`.",
                delete_after=8,
                mention_author=False,
                silent=is_test,
            )
            return

        display_url = format_masked_link(1, fixed_url, spoiler=should_blur)
        chunks = build_batch_reply_chunks([display_url], mentions, line_prefix="-# ")
        first_reply_id = None
        for chunk in chunks:
            sent_msg = await message.reply(
                content=chunk,
                allowed_mentions=allowed,
                mention_author=False,
                silent=is_test,
            )
            if first_reply_id is None:
                first_reply_id = sent_msg.id

        self._issue_suppression_token(message, source="relay", reply_id=first_reply_id)

    async def handle_single_social_message(self, message: Message, is_test: bool = False):
        """
        Directly fixes single raw TikTok / Instagram / Reddit links (replaces Keto):
        rewrites to tnktok.com / toinstagram.com / vxreddit.com, fuses !t pings,
        handles BLUR_ROLE_ID / ||spoiler||, checks 18+ tnktok fallback, and suppresses original.
        """
        link_matches = extract_link_matches(message.content)
        if len(link_matches) != 1:
            return

        raw_url, url_match = link_matches[0]
        fixed_url = fix_social_links(raw_url)
        if fixed_url == raw_url:
            return

        has_blur_role = any(r.id == BLUR_ROLE_ID for r in message.role_mentions) or has_blur_emoji(message.content) or is_problem_child(message.author)
        should_blur = has_blur_role or _is_link_spoilered(message.content, url_match)
        display_url = format_masked_link(1, fixed_url, spoiler=should_blur)

        async with self.action_lock:
            members_to_ping = await get_emoji_tag_members(message, include_author=is_test)
        mentions = [m.mention for m in members_to_ping]
        chunks = build_batch_reply_chunks([display_url], mentions, line_prefix="-# ")

        allowed = (
            discord.AllowedMentions.none()
            if is_test
            else discord.AllowedMentions(users=True, roles=False, everyone=False)
        )
        first_reply_id: int | None = None
        for chunk in chunks:
            sent_msg = await message.reply(
                content=chunk,
                allowed_mentions=allowed,
                mention_author=False,
                silent=is_test,
            )
            if first_reply_id is None:
                first_reply_id = sent_msg.id
            self._schedule_tnktok_check(sent_msg)

        self._issue_suppression_token(message, source="relay", reply_id=first_reply_id)

    async def handle_problem_child_attachments(self, message: Message, is_test: bool = False) -> bool:
        """
        Handles non-link attachments from members with PROBLEM_CHILD_ROLE_ID:
        - Properly spoilered images/videos -> untouched.
        - Any unspoilered video -> delete without reposting and notify user via DM
          (falls back to an 8s auto-deleting channel reply if DMs are closed).
        - Unspoilered image(s) (no unspoilered videos) -> download, delete original,
          and repost in the same Components V2 card format with media blurred.
        Returns True if the message was intercepted.
        """
        image_exts = {"jpg", "jpeg", "png", "gif", "webp", "bmp", "avif"}
        video_exts = {"mp4", "webm", "mov", "mkv", "avi", "m4v", "mpeg", "mpg"}

        def _kind(att: discord.Attachment) -> str:
            ct = (att.content_type or "").lower()
            if ct.startswith("image/"):
                return "image"
            if ct.startswith("video/"):
                return "video"
            ext = att.filename.rsplit(".", 1)[-1].lower() if "." in att.filename else ""
            if ext in image_exts:
                return "image"
            if ext in video_exts:
                return "video"
            return "other"

        classified = [(att, _kind(att)) for att in message.attachments]
        has_unspoilered_video = any(k == "video" and not att.is_spoiler() for att, k in classified)
        has_unspoilered_image = any(k == "image" and not att.is_spoiler() for att, k in classified)

        if not has_unspoilered_video and not has_unspoilered_image:
            return False

        # Case 1: Any unspoilered video -> delete without reposting + private notice
        if has_unspoilered_video:
            caption = (message.content or "").strip()
            try:
                await message.delete()
            except discord.Forbidden:
                print(f"[problem child] Missing 'Manage Messages' to delete video from {message.author} ({message.author.id})")
                return True
            except discord.NotFound:
                return True
            except discord.HTTPException as e:
                print(f"[problem child] Failed to delete video msg {message.id}: HTTP {e.status}: {e}")
                return True

            notice = (
                f"\u26a0\ufe0f Your message in {message.channel.mention} was deleted because videos "
                "must be **spoiler-tagged** before sending.\n"
                "Please re-upload the video marked as a **spoiler** (click the eye icon on the attachment before sending)."
            )
            if caption:
                notice += f"\n\nYour caption:\n> {caption[:1000]}"

            try:
                await message.author.send(notice)
            except (discord.Forbidden, discord.HTTPException):
                try:
                    await message.channel.send(
                        f"\u26a0\ufe0f {message.author.mention} Your video was deleted ? please **spoiler-tag** videos before sending.",
                        delete_after=8,
                        allowed_mentions=discord.AllowedMentions(users=True, roles=False, everyone=False),
                    )
                except discord.HTTPException:
                    pass

            print(f"[problem child] Deleted unspoilered video from {message.author} ({message.author.id})")
            return True

        # Case 2: Unspoilered image(s), no unspoilered videos -> download, delete, repost as V2 card
        media_atts = [(att, k) for att, k in classified if k in ("image", "video")]
        other_atts = [att for att, k in classified if k == "other"]

        files_to_send: list[discord.File] = []
        gallery_items: list[discord.MediaGalleryItem] = []

        for i, (att, k) in enumerate(media_atts):
            ext = att.filename.rsplit(".", 1)[-1].lower() if "." in att.filename else ("mp4" if k == "video" else "png")
            safe_ext = "".join(ch for ch in ext if ch.isalnum())[:8] or ("mp4" if k == "video" else "png")
            safe_name = f"media_{i}.{safe_ext}"
            try:
                f = await att.to_file(spoiler=True, filename=safe_name, description=att.description)
            except Exception as e:
                print(f"[problem child] Failed to download attachment {att.filename}: {e}")
                continue
            files_to_send.append(f)
            gallery_items.append(
                discord.MediaGalleryItem(
                    media=f"attachment://{f.filename}",
                    description=att.description[:1024] if att.description else None,
                    spoiler=True,
                )
            )

        for i, att in enumerate(other_atts):
            try:
                files_to_send.append(await att.to_file(spoiler=att.is_spoiler()))
            except Exception as e:
                print(f"[problem child] Failed to download other attachment {att.filename}: {e}")

        if not gallery_items:
            return False

        reply_ref = (
            message.reference.to_message_reference(fail_if_not_exists=False)
            if message.reference and message.reference.message_id
            else None
        )

        try:
            await message.delete()
        except discord.Forbidden:
            print(f"[problem child] Missing 'Manage Messages' to delete image from {message.author} ({message.author.id})")
            return True
        except discord.NotFound:
            return True
        except discord.HTTPException as e:
            print(f"[problem child] Failed to delete image msg {message.id}: HTTP {e.status}: {e}")
            return True

        clean_name = message.author.display_name.replace("\n", " ").replace("\r", " ").strip()
        caption = (message.content or "").strip()
        if is_test:
            caption = re.sub(r'^\s*!test\s*', '', caption, count=1, flags=re.IGNORECASE).strip()

        displays: list[discord.ui.TextDisplay] = [
            discord.ui.TextDisplay(f"**{clean_name}** \u2022 @{message.author.name}")
        ]
        if caption:
            if len(caption) > 3500:
                caption = caption[:3499].rstrip() + "\u2026"
            displays.append(discord.ui.TextDisplay(caption))

        view = discord.ui.LayoutView(timeout=None)
        container = discord.ui.Container()
        container.add_item(
            discord.ui.Section(
                *displays,
                accessory=SmallThumbnail(
                    media=message.author.display_avatar.url,
                    description=message.author.name,
                    spoiler=False,
                ),
            )
        )
        container.add_item(discord.ui.MediaGallery(*gallery_items))
        ts = int(message.created_at.timestamp())
        container.add_item(discord.ui.TextDisplay(f"-# <t:{ts}:R> \u2022 Auto-censored"))
        view.add_item(container)

        try:
            await message.channel.send(
                view=view,
                files=files_to_send,
                reference=reply_ref,
                allowed_mentions=discord.AllowedMentions.none(),
                silent=is_test,
            )
            print(f"[problem child] Reposted censored image(s) from {message.author} ({message.author.id})")
        except discord.HTTPException as e:
            print(f"[problem child] Failed to repost censored image(s) from {message.author}: HTTP {e.status}: {e}")

        return True

    async def on_message(self, message: Message):
        if message.author == self.user or message.guild is None:
            return


        if message.author.bot:
            return

        is_test = bool(re.match(r'^\s*!test(?:\s|$)', message.content, re.IGNORECASE))
        effective_content = (
            re.sub(r'^\s*!test\s*', '', message.content, count=1, flags=re.IGNORECASE)
            if is_test
            else message.content
        )
        content_lower = effective_content.lower()

        # ==========================================
        # 1. COMMANDS (!roles, !commands, !relay)
        # ==========================================
        if content_lower.startswith("!roles"):
            embed = discord.Embed(
                title="Select Your Roles",
                description="Click the buttons below to choose your roles!",
                color=discord.Color.blue()
            )
            await message.channel.send(embed=embed, view=MainRoleMenuView(), silent=is_test)
            return

        if content_lower.startswith("!commands"):
            embed = discord.Embed(
                title="Server Commands",
                description="Click the button below to see all available `!` commands!",
                color=discord.Color.blue(),
            )
            await message.channel.send(embed=embed, view=CommandsMenuView(), silent=is_test)
            return

        is_command = "relay" in content_lower and (
            self.user.mentioned_in(message) or content_lower.startswith("!relay")  # type: ignore
        )

        if is_command:
            await self.handle_relay_command(message, is_test=is_test)
            return

        # ==========================================
        # 2. BATCH PICK (!1, !2, ...)
        # ==========================================
        await self.handle_batch_pick_reply(message, is_test=is_test)

        # ==========================================
        # 3. BATCH LINKS (2+ links) + FUSED !t PINGS
        # ==========================================
        links = extract_links(message.content)
        has_unhide_cmd = bool(re.search(r'(?:^|\s)!u(?:\s|$)', message.content, re.IGNORECASE))

        # Problem child non-link media interception
        if not links and message.attachments and is_problem_child(message.author):
            if await self.handle_problem_child_attachments(message, is_test=is_test):
                return

        if len(links) >= 2 and not has_unhide_cmd:
            await self.handle_batch_links_message(message, is_test=is_test)
            return

        # ==========================================
        # 4. SINGLE-LINK GELBOORU HANDLING
        # ==========================================
        if len(links) == 1 and not has_unhide_cmd and extract_gelbooru_post_id(links[0]):
            await self.handle_single_gelbooru_message(message, is_test=is_test)
            return

        # ==========================================
        # 4.5. SINGLE RAW TWITTER / X / CUNNYX LINK (replaces Keto)
        # ==========================================
        if len(links) == 1 and not has_unhide_cmd and RAW_TWEET_URL_RE.search(links[0]):
            await self.handle_single_twitter_message(message, is_test=is_test)
            return

        # ==========================================
        # 4.6. SINGLE RAW TIKTOK / INSTAGRAM / REDDIT LINK
        # ==========================================
        if len(links) == 1 and not has_unhide_cmd and RAW_SOCIAL_LINK_RE.search(links[0]):
            await self.handle_single_social_message(message, is_test=is_test)
            return

        # ==========================================
        # 5. SINGLE-LINK BLUR ROLE HANDLING
        # ==========================================
        has_blur_role = any(role.id == BLUR_ROLE_ID for role in message.role_mentions) or has_blur_emoji(message.content) or is_problem_child(message.author)
        has_social_link = bool(SOCIAL_LINK_RE.search(message.content))
        links_all_spoilered = all_social_links_spoilered(message.content)

        if has_social_link and has_blur_role and not links_all_spoilered:
            fixed_content = fix_social_links(effective_content)
            role = message.guild.get_role(BLUR_ROLE_ID)
            role_name = role.name if role else "Sensitive Content"

            repost_text = (
                f"⚠️ **{message.author.display_name} triggered `{role_name}`:**\n"
                f"||{fixed_content}||"
            )
            sent_msg = await message.channel.send(
                repost_text,
                allowed_mentions=discord.AllowedMentions.none(),
                silent=is_test,
            )
            self._schedule_tnktok_check(sent_msg)
            self._schedule_dead_tweet_check(sent_msg, is_test=is_test)
            self._issue_suppression_token(message, source="relay", reply_id=sent_msg.id)
            return

        # ==========================================
        # 6. SINGLE TWEET LINK WATCH (fixer links or !u)
        # ==========================================
        if len(links) == 1:
            if (not has_unhide_cmd and TWEET_FIXER_URL_RE.search(links[0])) or (
                has_unhide_cmd and TWEET_URL_RE.search(links[0])
            ):
                self._schedule_external_dead_tweet_watch(
                    watched_msg=message,
                    original_msg=message,
                    is_test=is_test,
                )

        # ==========================================
        # 7. STANDALONE !t EMOJI TAGS (0 or 1 link)
        # ==========================================
        async with self.action_lock:
            await handle_emoji_tags(message, is_test=is_test)