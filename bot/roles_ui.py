import discord

from .config import (
    BOY_EMOJIS,
    BOY_LOVER_ROLE_ID,
    EMOJI_TRAIT_MAP,
    ROLE_CATEGORIES,
    _parse_role,
)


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


class CommandsMenuView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="See All Server Commands",
        style=discord.ButtonStyle.primary,
        emoji="📜",
        custom_id="commands_menu:list",
    )
    async def list_commands_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        embed = discord.Embed(
            title="📜 Server Commands",
            description="All available `!` commands. You can combine modifiers on the same message!",
            color=discord.Color.blue(),
        )
        embed.add_field(
            name="🛠️ General & Menus",
            value=(
                "`!roles` — Open the role selection menu.\n"
                "`!commands` — Spawn this commands menu.\n"
                "`!relay` — *Reply* to a message to relay it to the `#wind-catcher` "
                "(also works by mentioning the bot with `relay`).\n"
                "`!1`, `!2`, ... — *Reply* to a multi-link message to repost just that picked link."
            ),
            inline=False,
        )
        embed.add_field(
            name="🏷️ Tagging & Testing",
            value=(
                "`!t <emojis>` — Ping members with matching emoji roles "
                "(defaults to girl lovers unless `♂️` is included; respects `[-emoji]` nickname blacklists). "
                "Check `!roles` → **Info** for the emoji list.\n"
                "`!test` — Put at the start of a message to run it silently without pinging anyone "
                "(also includes you in `!t` tests)."
            ),
            inline=False,
        )
        embed.add_field(
            name="🔗 Link & Tweet Modifiers",
            value=(
                "`!en` — Pre-translate a tweet (and its quote) to English right on the card "
                "and switch the button to **Original**.\n"
                "`!m` — Stitch all images in a tweet left → right into one seamless panorama.\n"
                "`!u` — Leave a link unfixed / keep the default embed."
            ),
            inline=False,
        )
        embed.add_field(
            name="💡 Example",
            value="`!test !en !m https://x.com/user/status/123456 !t ♂️`",
            inline=False,
        )

        await interaction.response.send_message(embed=embed, ephemeral=True)