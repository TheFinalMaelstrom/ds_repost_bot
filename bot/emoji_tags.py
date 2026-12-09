import re

import discord
from discord import Message

from .config import BLACKLIST_RE, BOY_EMOJIS, BOY_LOVER_ROLE_ID, EMOJI_TRAIT_MAP
from .utils import _normalize_emoji


async def get_emoji_tag_members(
    message: Message,
    include_author: bool = False,
) -> list[discord.Member]:
    """Returns the list of members that should be pinged by !t in this message."""
    if message.guild is None or message.author.bot:
        return []

    match = re.search(r'(?:^|\s)!t\b(.*)$', message.content, re.IGNORECASE | re.DOTALL)
    if not match or not match.group(1).strip():
        return []

    norm_content = _normalize_emoji(match.group(1))

    is_boy_post = any(_normalize_emoji(e) in norm_content for e in BOY_EMOJIS)
    matched_trait_ids = {
        role_id
        for emoji, role_id in EMOJI_TRAIT_MAP.items()
        if _normalize_emoji(emoji) in norm_content
    }

    if not matched_trait_ids and not is_boy_post:
        return []

    if not message.guild.chunked:
        await message.guild.chunk(cache=True)
    members = list(message.guild.members)

    used_emojis = {
        _normalize_emoji(e)
        for e in (*EMOJI_TRAIT_MAP.keys(), *BOY_EMOJIS)
        if _normalize_emoji(e) in norm_content
    }

    already_pinged_user_ids = {u.id for u in message.mentions}
    already_pinged_role_ids = {r.id for r in message.role_mentions}

    members_to_ping: list[discord.Member] = []

    for member in members:
        if member.bot:
            continue

        if not include_author and member.id == message.author.id:
            print(f"[!t] Skipped {member.display_name} (author)")
            continue

        if member.id in already_pinged_user_ids:
            print(f"[!t] Skipped {member.display_name} (already @mentioned)")
            continue

        bl_matches = BLACKLIST_RE.findall(member.display_name)
        if bl_matches:
            bl_text = _normalize_emoji("".join(bl_matches))
            if any(e in bl_text for e in used_emojis):
                print(f"[!t] Skipped {member.display_name} (blacklist: {bl_matches})")
                continue

        member_role_ids = {r.id for r in member.roles}

        if member_role_ids & already_pinged_role_ids:
            print(f"[!t] Skipped {member.display_name} (already pinged via @role)")
            continue

        if is_boy_post:
            if BOY_LOVER_ROLE_ID not in member_role_ids:
                continue
        else:
            if matched_trait_ids and not (member_role_ids & matched_trait_ids):
                continue

        members_to_ping.append(member)

    print(
        f"[!t] is_boy_post={is_boy_post} | include_author={include_author} | used={used_emojis} | "
        f"members={len(members)}/{message.guild.member_count} | matched={len(members_to_ping)}"
    )
    return members_to_ping


async def handle_emoji_tags(message: Message, is_test: bool = False):
    members_to_ping = await get_emoji_tag_members(message, include_author=is_test)
    if not members_to_ping:
        return

    mentions = [m.mention for m in members_to_ping]
    chunk_size = 70
    allowed = (
        discord.AllowedMentions.none()
        if is_test
        else discord.AllowedMentions(users=True, roles=False, everyone=False)
    )

    for i in range(0, len(mentions), chunk_size):
        chunk = f"-# ||{' '.join(mentions[i : i + chunk_size])}||"
        await message.reply(
            chunk,
            allowed_mentions=allowed,
            mention_author=False,
            silent=is_test,
        )