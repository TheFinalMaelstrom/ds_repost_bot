import asyncio
import discord
from discord import Message
import os
import re
from dotenv import load_dotenv

# Set up only the intents this bot actually uses
intents = discord.Intents(
    guilds=True,
    members=True,          # Must be enabled in Dev Portal (Server Members Intent)
    guild_messages=True,
    message_content=True,  # Must be enabled in Dev Portal
)

# ==========================================
# CONSTANTS & CONFIG (Single Source of Truth)
# ==========================================
BLUR_ROLE_ID = 1573815516982935692

# Role ID for Boy Lover ("Yaoi & Boys")
BOY_LOVER_ROLE_ID = 1575135768316477472

# Emojis that mark a post as Boy Lover
BOY_EMOJIS = {"♂️"}  # :male_sign:

# Format: (Label, Role ID) OR (Label, Role ID, Emoji)
ROLE_CATEGORIES = {
    "games": {
        "title": "🎮 Games",
        "placeholder": "Choose what games you're interested in...",
        "roles": [
            ("Blue Archive", "1572323433960702153"),
            ("Fate Series", "1557308005735727164"),
            ("Pokemon", "1558776797141925978"),
            ("Genshin Impact", "1576805475000000676"),
            ("Umamusume", "1575135905134682143"),
            ("Zenless Zone Zero", "1532406509810487439"),
        ],
    },
    "kinks": {
        "title": "🎀 Kinks",
        "placeholder": "Choose your interests...",
        "roles": [
            ("Armpits", "1576483358278688919", "🕳️"),
            ("Blowjob", "1576483438100353109", "🌬️"),
            ("Fat & Chubby", "1576804498687402025", "🐷"),
            ("Feet & Shoes", "1576446897265188944", "🦶"),
            ("Furry", "1573814780089733234", "🐾"),
            ("Futanari", "1566145637270167632", "🍆"),
            ("Glasses", "1575291858102394950", "👓"),
            ("Guro & Ryona", "1573815516982935692", "🩸"),
            ("Handjob", "1576805392477069322", "✊"),
            ("Lolicon or Shotacon", "1569713677215469662", "🍭"),
            ("Mature & Old", "1576804735120445560", "🧓"),
            ("Muscular & Athletic", "1576483708783829023", "💪"),
            ("Paizuri & Naizuri", "1575368350509305926", "🍒"),
            ("Shortstacks", "1575369174266548344", "📏"),
            ("Yaoi & Boys", "1575135768316477472", "♂️"),
            ("Yuri", "1526456128458985542", "🌸"),
            ("Zoophilia", "1576805028138717225", "🐴"),
        ],
    },
    "music": {
        "title": "🎵 Music",
        "placeholder": "Choose your favorite genres...",
        "roles": [
            ("Vocaloid", "1573812371137372170"),
            ("R&B", "1573812584446955681"),
            ("Rock", "1573812659319742605"),
        ],
    },
}


def _parse_role(entry: tuple) -> tuple[str, str, str | None]:
    if len(entry) == 3:
        return entry[0], entry[1], entry[2]
    return entry[0], entry[1], None


# Auto-built from ROLE_CATEGORIES (excludes BOY_LOVER_ROLE_ID since BOY_EMOJIS handles it)
EMOJI_TRAIT_MAP: dict[str, int] = {
    emoji: int(rid)
    for cat in ROLE_CATEGORIES.values()
    for _, rid, emoji in map(_parse_role, cat["roles"])
    if emoji and int(rid) != BOY_LOVER_ROLE_ID
}

# Single source of truth for which domains trigger a repost
SOCIAL_LINK_RE = re.compile(
    r'https?://(?:www\.)?(twitter\.com|x\.com|tiktok\.com|instagram\.com)'
)

# Matches nickname blacklists like "Maria [-🦶🩸]"
BLACKLIST_RE = re.compile(r'\[-(.*?)\]')


# ==========================================
# HELPER FUNCTIONS
# ==========================================
def fix_social_links(text: str) -> str:
    """Finds social media links and replaces them with embedding-friendly domains."""
    text = re.sub(r'https?://(?:www\.)?(twitter\.com|x\.com)', 'https://cunnyx.com', text)
    text = re.sub(r'https?://(?:www\.)?(tiktok\.com)', 'https://tnktok.com', text)
    text = re.sub(r'https?://(?:www\.)?(instagram\.com)', 'https://toinstagram.com', text)
    return text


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


def is_keto(message: Message) -> bool:
    """True if the message was authored by the Keto bot."""
    if not message.author.bot:
        return False
    keto_id = int(os.getenv("KETO_BOT_ID", "0") or 0)
    if keto_id:
        return message.author.id == keto_id
    return "keto" in message.author.name.lower()


def _normalize_emoji(text: str) -> str:
    """Strips invisible variation selectors so emojis match reliably."""
    return text.replace("\ufe0f", "")


async def handle_emoji_tags(message: Message):
    if message.guild is None or message.author.bot:
        return

    # Only read everything AFTER "!t"
    match = re.search(r'(?:^|\s)!t\b(.*)$', message.content, re.IGNORECASE | re.DOTALL)
    if not match or not match.group(1).strip():
        return

    norm_content = _normalize_emoji(match.group(1))

    is_boy_post = any(_normalize_emoji(e) in norm_content for e in BOY_EMOJIS)
    matched_trait_ids = {
        role_id
        for emoji, role_id in EMOJI_TRAIT_MAP.items()
        if _normalize_emoji(emoji) in norm_content
    }

    # No valid tag emojis found -> do nothing
    if not matched_trait_ids and not is_boy_post:
        return

    # Ensure we have ALL server members (fallback to REST fetch if cache is incomplete)
    members = list(message.guild.members)
    if not message.guild.chunked or (
        message.guild.member_count and len(members) < message.guild.member_count
    ):
        members = [m async for m in message.guild.fetch_members(limit=None)]

    # All tag emojis present in this !t post (normalized)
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

        if member.id == message.author.id:
            print(f"[!t] Skipped {member.display_name} (author)")
            continue

        if member.id in already_pinged_user_ids:
            print(f"[!t] Skipped {member.display_name} (already @mentioned)")
            continue

        # Skip if any emoji in this post is inside the member's [-...] blacklist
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
            # Boy posts ping all Boy Lovers regardless of trait roles
            if BOY_LOVER_ROLE_ID not in member_role_ids:
                continue
        else:
            # Non-boy posts filter by the tagged trait roles
            if matched_trait_ids and not (member_role_ids & matched_trait_ids):
                continue

        members_to_ping.append(member)

    print(
        f"[!t] is_boy_post={is_boy_post} | used={used_emojis} | "
        f"members={len(members)}/{message.guild.member_count} | matched={len(members_to_ping)}"
    )

    if not members_to_ping:
        return

    # Send mentions in chunks to stay safely under Discord's 2000-char limit
    mentions = [m.mention for m in members_to_ping]
    chunk_size = 70
    allowed = discord.AllowedMentions(users=True, roles=False, everyone=False)

    for i in range(0, len(mentions), chunk_size):
        chunk = f"-# ||{' '.join(mentions[i : i + chunk_size])}||"
        await message.reply(chunk, allowed_mentions=allowed, mention_author=False)


# ==========================================
# MULTI-SELECT ROLE VIEW & MAIN MENU
# ==========================================
class RoleMultiSelectView(discord.ui.View):
    def __init__(self, category_key: str, member: discord.Member, interaction: discord.Interaction):
        super().__init__(timeout=300)
        self.interaction = interaction
        self.category = ROLE_CATEGORIES[category_key]
        current_role_ids = {r.id for r in member.roles}

        options = [
            discord.SelectOption(
                label=label,
                value=rid,
                emoji=emoji,
                default=(int(rid) in current_role_ids),
            )
            for label, rid, emoji in map(_parse_role, self.category["roles"])
        ]

        # Track currently staged selections (starts with roles the user already has)
        self.selected_values: set[str] = {opt.value for opt in options if opt.default}

        self.role_select = discord.ui.Select(
            placeholder=self.category["placeholder"],
            min_values=0,
            max_values=len(options),
            options=options,
        )
        self.role_select.callback = self.on_select
        self.add_item(self.role_select)

    def build_content(self) -> str:
        selected_names = [
            label for label, rid, _ in map(_parse_role, self.category["roles"])
            if rid in self.selected_values
        ]
        summary = ", ".join(f"**{name}**" for name in selected_names) if selected_names else "*None*"
        return (
            f"**{self.category['title']}**\n"
            "Select all roles you want from the dropdown below, then click **Confirm**.\n"
            "*(Unchecking a role you already have will remove it.)*\n\n"
            f"**Currently selected:** {summary}"
        )

    async def on_select(self, interaction: discord.Interaction):
        self.interaction = interaction
        self.selected_values = set(self.role_select.values)
        for opt in self.role_select.options:
            opt.default = opt.value in self.selected_values

        await interaction.response.edit_message(content=self.build_content(), view=self)

    async def on_timeout(self):
        try:
            await self.interaction.edit_original_response(
                content="⌛ This role menu timed out. Click a button above to open a new one.",
                view=None,
            )
        except discord.HTTPException:
            pass

    @discord.ui.button(label="Confirm", style=discord.ButtonStyle.success, emoji="✅", row=1)
    async def confirm_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            await interaction.response.edit_message(
                content="❌ This menu can only be used in a server.", view=None
            )
            return

        member = interaction.user
        guild = interaction.guild

        category_role_ids = {int(rid) for _, rid, _ in map(_parse_role, self.category["roles"])}
        target_ids = {int(rid) for rid in self.selected_values}
        current_ids = {r.id for r in member.roles}

        to_add_ids = target_ids - current_ids
        to_remove_ids = (category_role_ids - target_ids) & current_ids

        roles_to_add = [r for rid in to_add_ids if (r := guild.get_role(rid)) is not None]
        roles_to_remove = [r for rid in to_remove_ids if (r := guild.get_role(rid)) is not None]
        missing_count = (len(to_add_ids) - len(roles_to_add)) + (len(to_remove_ids) - len(roles_to_remove))

        if not roles_to_add and not roles_to_remove:
            msg = "ℹ️ No role changes were made."
            if missing_count:
                msg += " (Some configured Role IDs were not found on the server.)"
            await interaction.response.edit_message(content=msg, view=None)
            return

        try:
            if roles_to_add:
                await member.add_roles(*roles_to_add, reason="Role selection menu")
            if roles_to_remove:
                await member.remove_roles(*roles_to_remove, reason="Role selection menu")
        except discord.Forbidden:
            await interaction.response.edit_message(
                content="❌ I don't have permission to update one or more of these roles. Make sure my bot role is higher in the Role settings.",
                view=None,
            )
            return
        except discord.HTTPException as e:
            await interaction.response.edit_message(
                content=f"❌ Failed to update roles: {e}", view=None
            )
            return

        lines = [f"✅ Updated your **{self.category['title']}** roles!"]
        if roles_to_add:
            lines.append("➕ **Added:** " + ", ".join(f"**{r.name}**" for r in roles_to_add))
        if roles_to_remove:
            lines.append("➖ **Removed:** " + ", ".join(f"**{r.name}**" for r in roles_to_remove))
        if missing_count:
            lines.append("⚠️ Some configured Role IDs could not be found on the server.")

        await interaction.response.edit_message(content="\n".join(lines), view=None)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary, emoji="✖️", row=1)
    async def cancel_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.edit_message(content="❌ Role selection cancelled.", view=None)


class MainRoleMenuView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    async def _open_category(self, interaction: discord.Interaction, category_key: str):
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message(
                "❌ This command can only be used in a server.", ephemeral=True
            )
            return

        view = RoleMultiSelectView(category_key, interaction.user, interaction)
        await interaction.response.send_message(
            content=view.build_content(), view=view, ephemeral=True
        )

    @discord.ui.button(
        label="Games", style=discord.ButtonStyle.primary, emoji="🎮", custom_id="role_menu:games"
    )
    async def games_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._open_category(interaction, "games")

    @discord.ui.button(
        label="Kinks", style=discord.ButtonStyle.danger, emoji="🎀", custom_id="role_menu:kinks"
    )
    async def kinks_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._open_category(interaction, "kinks")

    @discord.ui.button(
        label="Music", style=discord.ButtonStyle.success, emoji="🎵", custom_id="role_menu:music"
    )
    async def music_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._open_category(interaction, "music")

    @discord.ui.button(
        label="Info", style=discord.ButtonStyle.secondary, emoji="ℹ️", custom_id="role_menu:info"
    )
    async def info_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message(
                "❌ This command can only be used in a server.", ephemeral=True
            )
            return

        guild = interaction.guild
        member_role_ids = {r.id for r in interaction.user.roles}

        code_names = {
            int(rid): label
            for cat in ROLE_CATEGORIES.values()
            for label, rid, _ in map(_parse_role, cat["roles"])
        }

        # Combine Boy Lover + all emoji-mapped trait roles
        all_entries: list[tuple[int, str]] = [
            (BOY_LOVER_ROLE_ID, " / ".join(sorted(BOY_EMOJIS)))
        ] + [(role_id, emoji) for emoji, role_id in EMOJI_TRAIT_MAP.items()]

        your_lines: list[str] = []
        other_lines: list[str] = []

        for role_id, emoji_display in all_entries:
            code_name = code_names.get(role_id)
            role = guild.get_role(role_id)
            server_name = role.name if role else None

            if code_name and server_name and code_name.lower() != server_name.lower():
                display_name = f"**{code_name}** ({server_name})"
            elif code_name or server_name:
                display_name = f"**{code_name or server_name}**"
            else:
                display_name = f"**Role {role_id}**"

            line = f"{emoji_display} — {display_name}"

            if role_id in member_role_ids:
                your_lines.append(f"✅ {line}")
            else:
                other_lines.append(line)

        embed = discord.Embed(
            title="ℹ️ Emoji Tag Guide",
            description=(
                "Use `!t` followed by emojis to ping matching members.\n"
                "Posts default to **girl lovers** unless you include `♂️`."
            ),
            color=discord.Color.blurple(),
        )
        embed.add_field(
            name="⭐ Your Roles",
            value="\n".join(your_lines) if your_lines else "*You don't have any tag roles yet.*",
            inline=False,
        )
        embed.add_field(
            name="📋 Other Tag Roles",
            value="\n".join(other_lines) if other_lines else "*You have all tag roles!*",
            inline=False,
        )

        await interaction.response.send_message(embed=embed, ephemeral=True)


# ==========================================
# MAIN BOT CLASS
# ==========================================
class MyClient(discord.Client):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.action_lock = asyncio.Lock()

    async def setup_hook(self):
        # Keeps !roles buttons working across bot restarts
        self.add_view(MainRoleMenuView())

    async def on_ready(self):
        print(f'Logged in as {self.user} (ID: {self.user.id})') # type: ignore
        print('------')

    async def on_message(self, message: Message):
        if message.author == self.user or message.guild is None:
            return

        # ==========================================
        # 0. HANDLE KETO REPLIES
        # ==========================================
        if is_keto(message):
            if message.reference and message.reference.message_id:
                try:
                    ref = await message.channel.fetch_message(message.reference.message_id)
                except (discord.NotFound, discord.HTTPException) as e:
                    print(f"Keto reply: could not fetch referenced message: {e}")
                    return

                if any(r.id == BLUR_ROLE_ID for r in ref.role_mentions):
                    if all_social_links_spoilered(ref.content):
                        return
                    try:
                        await message.delete()
                        print("Deleted Keto's reply to a blurred message.")
                    except discord.Forbidden:
                        print("Missing 'Manage Messages' to delete Keto's reply.")
                    except discord.HTTPException as e:
                        print(f"Failed to delete Keto's reply: {e}")
                    return

                has_unhide_cmd = bool(re.search(r'(?:^|\s)!u(?:\s|$)', ref.content, re.IGNORECASE))
                link_count = len(re.findall(r'https?://\S+', ref.content))

                # If "!u" is used OR there are 2+ links, delete Keto's reply and keep original embeds
                if has_unhide_cmd or link_count >= 2:
                    try:
                        await message.delete()
                        reason = "!u" if has_unhide_cmd else f"{link_count} links"
                        print(f"Deleted Keto's reply due to {reason}.")
                    except discord.Forbidden:
                        print("Missing 'Manage Messages' to delete Keto's reply.")
                    except discord.HTTPException as e:
                        print(f"Failed to delete Keto's reply: {e}")
                    return

                # Wait briefly so Discord finishes unfurling and !t tagging finishes first
                await asyncio.sleep(0.5)
                async with self.action_lock:
                    try:
                        ref = await message.channel.fetch_message(message.reference.message_id)
                        if not ref.flags.suppress_embeds:
                            await ref.edit(suppress=True)
                    except discord.Forbidden:
                        print("Missing 'Manage Messages' to unembed target message.")
                    except (discord.NotFound, discord.HTTPException) as e:
                        print(f"Failed to unembed target message: {e}")
            return

        content_lower = message.content.lower()

        has_blur_role = any(role.id == BLUR_ROLE_ID for role in message.role_mentions)
        has_social_link = bool(SOCIAL_LINK_RE.search(message.content))
        links_all_spoilered = all_social_links_spoilered(message.content)

        # ==========================================
        # 1. HANDLE SOCIAL LINKS (Text-only, no file downloads)
        # ==========================================
        if has_social_link and has_blur_role and not links_all_spoilered:
            try:
                await message.edit(suppress=True)
            except discord.Forbidden:
                print("Missing 'Manage Messages' permission to suppress original embed.")
            except Exception as e:
                print(f"Could not suppress embed: {e}")

            fixed_content = fix_social_links(message.content)
            role = message.guild.get_role(BLUR_ROLE_ID)
            role_name = role.name if role else "Sensitive Content"

            repost_text = (
                f"⚠️ **{message.author.display_name} triggered `{role_name}`:**\n"
                f"||{fixed_content}||"
            )
            await message.channel.send(repost_text)
            return

        # ==========================================
        # 2. COMMANDS (!roles, !t emoji tags, and !relay)
        # ==========================================
        if content_lower.startswith("!roles"):
            embed = discord.Embed(
                title="Select Your Roles",
                description="Click the buttons below to choose your roles!",
                color=discord.Color.blue()
            )
            await message.channel.send(embed=embed, view=MainRoleMenuView())
            return

        is_command = "relay" in content_lower and (self.user.mentioned_in(message) or content_lower.startswith("!relay")) # type: ignore

        if not is_command:
            async with self.action_lock:
                await handle_emoji_tags(message)
            return

        if not message.reference:
            await message.reply("You must use this command as a reply to the message you want to relay.")
            return

        assert message.reference is not None

        try:
            replied_message = await message.channel.fetch_message(message.reference.message_id)
        except discord.NotFound:
            await message.reply("Could not find the original replied message.")
            return

        target_thread_id_str = os.getenv('TARGET_THREAD_ID')
        if not target_thread_id_str:
            await message.reply("Target Thread ID is not configured in the bot's `.env` file.")
            return

        try:
            target_thread = self.get_channel(int(target_thread_id_str))
            if not target_thread:
                target_thread = await self.fetch_channel(int(target_thread_id_str))
        except Exception as e:
            await message.reply(f"Could not find the target thread. Error: {e}")
            return

        if not isinstance(target_thread, (discord.TextChannel, discord.Thread, discord.VoiceChannel)):
            await message.reply("The target channel is not a text channel or thread that I can send messages to.")
            return

        content = replied_message.content
        attachments = replied_message.attachments

        if not content and not attachments:
            await message.reply("The replied message has no text or attachments to relay.")
            return

        jump_link = f"➡️ **[Jump to original message]({replied_message.jump_url})**"
        if content:
            body = content
            if attachments:
                body += "\n*(+ attachment(s) in original message)*"
        else:
            body = "*(Attachment(s) only — click the jump link above to view)*"

        relay_text = f"**Relayed from {replied_message.author.display_name}:**\n{jump_link}\n\n{body}"

        try:
            allowed_mentions = discord.AllowedMentions(everyone=False, users=False, roles=False)
            await target_thread.send(
                content=relay_text,
                allowed_mentions=allowed_mentions
            )
            await message.add_reaction("✅")
        except discord.Forbidden:
            await message.reply("I do not have permission to send messages in that target thread.")
        except Exception as e:
            await message.reply(f"An error occurred while relaying: {e}")


# ==========================================
# LOAD ENV AND RUN
# ==========================================
load_dotenv()
TOKEN = os.getenv('DISCORD_TOKEN')

if TOKEN is None:
    raise ValueError("DISCORD_TOKEN is missing from the .env file")

discord.utils.setup_logging()


async def main():
    delay = 30
    while True:
        client = MyClient(intents=intents, max_messages=None)
        try:
            async with client:
                await client.start(TOKEN)
        except discord.HTTPException as e:
            if e.status == 429:
                print(f"Rate limited (429) on login. Waiting {delay}s before retrying...")
                await asyncio.sleep(delay)
                delay = min(delay * 2, 300)  # Cap at 5 minutes
            else:
                raise


asyncio.run(main())
