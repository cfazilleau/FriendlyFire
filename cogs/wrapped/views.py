import discord

OPEN_BUTTON_ID = 'wrapped:open'


class WrappedView(discord.ui.View):
    """Persistent "Open my Wrapped" button. Registered in on_ready so it survives restarts."""

    def __init__(self, cog, guild_id: int | None = None):
        super().__init__(timeout=None)
        self.cog = cog

        # Localise the label when sending; the persistent instance only needs the custom_id.
        if guild_id is not None:
            for child in self.children:
                if isinstance(child, discord.ui.Button) and child.custom_id == OPEN_BUTTON_ID:
                    child.label = self.cog.bot.t('wrapped.button', guild_id)

    @discord.ui.button(label='Open my Wrapped', emoji='🎁', style=discord.ButtonStyle.success, custom_id=OPEN_BUTTON_ID)
    async def open_wrapped(self, button: discord.ui.Button, interaction: discord.Interaction):
        await self.cog.open_card(interaction)
