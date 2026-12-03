import asyncio
import io
import re
import traceback
from collections import Counter
from datetime import date, datetime, timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import discord
from discord import option
from discord.ext import commands
from pymongo.asynchronous.collection import AsyncCollection

from src import FriendlyFire, BaseCog
from .crawler import WrappedCrawler
from .views import WrappedView
from .wrapped_image import CardData, Fonts, Tile, hex_to_rgb, render_card

WEEKDAYS = ['monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday']
MONTHS = ['january', 'february', 'march', 'april', 'may', 'june', 'july',
          'august', 'september', 'october', 'november', 'december']
NIGHT_HOURS = (22, 23, 0, 1, 2, 3, 4)
MORNING_HOURS = (5, 6, 7, 8)
MIN_MESSAGES_FOR_BADGE = 20
THREAD_ARCHIVE_MINUTES = 10080  # one week
CUSTOM_EMOJI_ID = re.compile(r'<a?:\w+:(\d+)>')


def pick_badge(stats: dict, stars: int) -> str:
    """Return the badge key for a user's stats (first matching rule wins)."""
    if stars >= 20:
        return 'starboard_legend'
    if stats.get('longest_streak', 0) >= 30:
        return 'streak_master'
    messages = stats.get('messages', 0)
    if messages >= MIN_MESSAGES_FOR_BADGE:
        hours = stats.get('hours', [0] * 24)
        if sum(hours[h] for h in NIGHT_HOURS) / messages >= 0.4:
            return 'night_owl'
        if sum(hours[h] for h in MORNING_HOURS) / messages >= 0.3:
            return 'early_bird'
        if stats.get('words', 0) / messages >= 20:
            return 'novelist'
        if stats.get('attachments', 0) / messages >= 0.25:
            return 'media_maven'
        if stats.get('emoji_total', 0) / messages >= 0.5:
            return 'emoji_enthusiast'
        if stats.get('partners', 0) >= 15:
            return 'social_butterfly'
    return 'regular'


def _argmax(values: list[int]) -> int:
    return max(range(len(values)), key=values.__getitem__)


def _aware(value: datetime) -> datetime:
    # pymongo returns naive UTC datetimes
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


class Wrapped(BaseCog):
    def __init__(self, bot: FriendlyFire):
        super().__init__(bot, 'wrapped', {
            'timezone': 'UTC',
            'excludedChannels': [],
            'accentColor': '#1DB954',
            'fontPathRegular': 'assets/fonts/Montserrat-Regular.ttf',
            'fontPathBold': 'assets/fonts/Montserrat-Bold.ttf',
            'fontPathBlack': 'assets/fonts/Montserrat-ExtraBold.ttf',
        })
        self._crawls: dict[int, asyncio.Task] = {}
        self._pending_cards: set[tuple[int, int]] = set()

    @commands.Cog.listener()
    async def on_ready(self):
        self.bot.add_view(WrappedView(self))
        self.log("Registered persistent Wrapped view.")

    wrappedGroup = discord.SlashCommandGroup(
        name="wrapped",
        description="Yearly server recap",
        default_member_permissions=discord.Permissions(administrator=True),
        contexts=[discord.InteractionContextType.guild],
    )

    # ------------------------------------------------------------------ commands

    @wrappedGroup.command(name="start", description="Crawl the year's messages, then post the Wrapped button in this channel")
    @option(name="year", description="Year to recap (defaults to the current year)", required=False, input_type=int, min_value=2015)
    @option(name="channel", parameter_name="only_channel", description="Only crawl this channel, for a quick test run",
            required=False, input_type=discord.SlashCommandOptionType.channel,
            channel_types=[discord.ChannelType.text, discord.ChannelType.voice, discord.ChannelType.forum])
    async def start(self, ctx: discord.ApplicationContext, year: int = None, only_channel: discord.abc.GuildChannel = None):
        await ctx.defer(ephemeral=True)
        gid = ctx.guild_id
        self.log(f"Wrapped start issued by {ctx.author.name}. year={year} channel={getattr(only_channel, 'name', None)}", ctx.guild)

        if gid in self._crawls:
            await ctx.respond(self.bot.t('wrapped.already_running', gid))
            return
        if not await self._check_post_channel(ctx):
            return

        tz = self._tz(gid)
        now = datetime.now(tz)
        year = year or now.year
        if year > now.year:
            await ctx.respond(self.bot.t('wrapped.invalid_year', gid, year=year))
            return
        start = datetime(year, 1, 1, tzinfo=tz)
        end = min(datetime(year + 1, 1, 1, tzinfo=tz), now)

        try:
            progress = await ctx.channel.send(self.bot.t('wrapped.progress_starting', gid, year=year))
        except discord.HTTPException as e:
            self.log(f"Failed to send Wrapped progress message: {e}", ctx.guild)
            await ctx.respond(self.bot.t('wrapped.missing_permissions', gid, channel=ctx.channel.mention))
            return

        only_id = only_channel.id if only_channel else None
        task = asyncio.create_task(self._crawl_and_post(ctx.guild, ctx.channel, progress, year, start, end, only_id))
        self._crawls[gid] = task
        task.add_done_callback(lambda _t, g=gid: self._crawls.pop(g, None))

        if only_channel:
            await ctx.respond(self.bot.t('wrapped.started_partial', gid, year=year, channel=only_channel.mention))
        else:
            await ctx.respond(self.bot.t('wrapped.started', gid, year=year))

    @wrappedGroup.command(name="post", description="Post the Wrapped button in this channel again, from the last crawl")
    @option(name="year", description="Year to post (defaults to the latest crawled year)", required=False, input_type=int)
    async def post(self, ctx: discord.ApplicationContext, year: int = None):
        await ctx.defer(ephemeral=True)
        gid = ctx.guild_id
        self.log(f"Wrapped post issued by {ctx.author.name} in #{ctx.channel.name}. year={year}", ctx.guild)

        runs: AsyncCollection = await self.bot.mongo.get_collection(gid, 'wrapped_runs')
        if year is not None:
            run = await runs.find_one({'year': year})
        else:
            run = await runs.find_one({}, sort=[('year', -1)])
        if not run:
            await ctx.respond(self.bot.t('wrapped.no_data', gid))
            return
        if run.get('scope_channel_id'):
            await ctx.respond(self.bot.t('wrapped.partial_run', gid, year=run['year'], channel=f"<#{run['scope_channel_id']}>"))
            return
        if not await self._check_post_channel(ctx):
            return

        try:
            message = await self._post_wrapped(ctx.guild, ctx.channel, run['year'])
        except discord.HTTPException as e:
            self.log(f"Failed to post Wrapped message: {e}", ctx.guild)
            await ctx.respond(self.bot.t('wrapped.missing_permissions', gid, channel=ctx.channel.mention))
            return
        await ctx.respond(self.bot.t('wrapped.posted', gid, url=message.jump_url))

    @wrappedGroup.command(name="cancel", description="Cancel the running Wrapped crawl")
    async def cancel(self, ctx: discord.ApplicationContext):
        await ctx.defer(ephemeral=True)
        self.log(f"Wrapped cancel issued by {ctx.author.name}", ctx.guild)
        task = self._crawls.get(ctx.guild_id)
        if task is None:
            await ctx.respond(self.bot.t('wrapped.not_running', ctx.guild_id))
            return
        task.cancel()
        await ctx.respond(self.bot.t('wrapped.cancelled', ctx.guild_id))

    async def _check_post_channel(self, ctx: discord.ApplicationContext) -> bool:
        if not isinstance(ctx.channel, discord.TextChannel):
            await ctx.respond(self.bot.t('wrapped.wrong_channel', ctx.guild_id))
            return False
        perms = ctx.channel.permissions_for(ctx.guild.me)
        if not (perms.send_messages and perms.create_public_threads and perms.send_messages_in_threads
                and perms.attach_files and perms.embed_links):
            await ctx.respond(self.bot.t('wrapped.missing_permissions', ctx.guild_id, channel=ctx.channel.mention))
            return False
        return True

    # ------------------------------------------------------------------ crawl

    async def _crawl_and_post(self, guild: discord.Guild, channel: discord.TextChannel, progress: discord.Message,
                              year: int, start: datetime, end: datetime, only: int | None):
        gid = guild.id

        async def on_progress(done: int, total: int, name: str, scanned: int):
            text = self.bot.t('wrapped.progress', gid, year=year, done=done, total=total,
                              channel=name or '…', messages=self._num(scanned, gid))
            try:
                await progress.edit(content=text)
            except discord.HTTPException:
                pass

        excluded = {int(c) for c in self.config.get('excludedChannels', gid) or [] if str(c).isdigit()}
        crawler = WrappedCrawler(guild, start, end, self._tz(gid), excluded, on_progress,
                                 lambda m: self.log(m, guild), only)
        try:
            began = datetime.now(timezone.utc)
            result = await crawler.run()
            docs = result.user_documents(year)
            self.log(f"Wrapped crawl done in {datetime.now(timezone.utc) - began}: "
                     f"{crawler.scanned} messages scanned, {len(docs)} members", guild)
            # Shielded so a late /wrapped cancel can't leave the stats half-replaced.
            await asyncio.shield(self._save_run(gid, year, start, end, only, docs, result.server_summary()))

            if not docs:
                await progress.edit(content=self.bot.t('wrapped.progress_empty', gid, year=year))
                return
            await self._post_wrapped(guild, channel, year)
            await progress.delete()
        except asyncio.CancelledError:
            self.log("Wrapped crawl cancelled", guild)
            try:
                await progress.edit(content=self.bot.t('wrapped.progress_cancelled', gid))
            except discord.HTTPException:
                pass
            raise
        except Exception as e:
            self.log(f"Wrapped crawl failed: {e!r}\n{traceback.format_exc()}", guild)
            try:
                await progress.edit(content=self.bot.t('wrapped.progress_failed', gid, error=str(e)[:200]))
            except discord.HTTPException:
                pass

    async def _save_run(self, gid: int, year: int, start: datetime, end: datetime, only: int | None,
                        docs: list[dict], server: dict):
        stats: AsyncCollection = await self.bot.mongo.get_collection(gid, 'wrapped_stats')
        runs: AsyncCollection = await self.bot.mongo.get_collection(gid, 'wrapped_runs')
        await stats.create_index([('year', 1), ('user_id', 1)], unique=True)
        await stats.delete_many({'year': year})
        if docs:
            await stats.insert_many(docs)
        await runs.update_one({'year': year}, {'$set': {
            'year': year,
            'period_start': start,
            'period_end': end,
            'crawled_at': datetime.now(timezone.utc),
            'scope_channel_id': str(only) if only else None,
            'server': server,
        }}, upsert=True)

    async def _post_wrapped(self, guild: discord.Guild, channel: discord.TextChannel, year: int) -> discord.Message:
        gid = guild.id
        runs: AsyncCollection = await self.bot.mongo.get_collection(gid, 'wrapped_runs')
        run = await runs.find_one({'year': year})
        server = run['server']
        start, end = self._period(run, self._tz(gid))

        embed = discord.Embed(
            title=self.bot.t('wrapped.embed_title', gid, year=year),
            description=self.bot.t('wrapped.embed_description', gid,
                                   messages=self._num(server['total_messages'], gid),
                                   members=self._num(server['active_members'], gid),
                                   channels=self._num(server['channel_count'], gid)),
            color=discord.Color.from_rgb(*self._accent(gid)),
        )
        embed.set_footer(text=self._period_text(start, end, gid))

        message = await channel.send(embed=embed, view=WrappedView(self, gid))
        await runs.update_one({'_id': run['_id']}, {'$addToSet': {'message_ids': str(message.id)}})
        thread = await message.create_thread(name=self.bot.t('wrapped.thread_name', gid, year=year),
                                             auto_archive_duration=THREAD_ARCHIVE_MINUTES)
        self.log(f"Posted Wrapped {year} message in #{channel.name}", guild)

        try:
            image = await self._render_server_card(guild, run)
            await thread.send(content=self.bot.t('wrapped.server_card_content', gid, year=year),
                              file=discord.File(io.BytesIO(image), filename='wrapped-server.png'))
        except Exception as e:
            self.log(f"Failed to post server Wrapped card: {e!r}\n{traceback.format_exc()}", guild)
        return message

    # ------------------------------------------------------------------ button

    async def open_card(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        guild, user, gid = interaction.guild, interaction.user, interaction.guild_id
        self.log(f"Wrapped card requested by {user.name}", guild)

        async def reply(key: str, **kwargs):
            await interaction.followup.send(self.bot.t(f'wrapped.{key}', gid, **kwargs), ephemeral=True)

        message_key = str(interaction.message.id)
        runs: AsyncCollection = await self.bot.mongo.get_collection(gid, 'wrapped_runs')
        run = await runs.find_one({'message_ids': message_key})
        if not run:
            await reply('run_not_found')
            return

        year = run['year']
        stats_col: AsyncCollection = await self.bot.mongo.get_collection(gid, 'wrapped_stats')
        stats = await stats_col.find_one({'year': year, 'user_id': str(user.id)})
        if not stats:
            await reply('no_stats', year=year)
            return
        existing = (stats.get('cards') or {}).get(message_key)
        if existing:
            await reply('already_has_card', url=existing)
            return

        pending_key = (interaction.message.id, user.id)
        if pending_key in self._pending_cards:
            await reply('card_in_progress')
            return
        self._pending_cards.add(pending_key)
        try:
            thread = await self._get_thread(interaction.message, year)
            image = await self._render_user_card(guild, user, stats, run)
            card = await thread.send(
                content=self.bot.t('wrapped.card_content', gid, user=user.mention, year=year),
                file=discord.File(io.BytesIO(image), filename='wrapped.png'),
                allowed_mentions=discord.AllowedMentions(users=[user]),
            )
            await stats_col.update_one({'_id': stats['_id']}, {'$set': {f'cards.{message_key}': card.jump_url}})
            self.log(f"Posted Wrapped card for {user.name}", guild)
            await reply('card_ready', url=card.jump_url)
        except Exception as e:
            self.log(f"Failed to build Wrapped card for {user.name}: {e!r}\n{traceback.format_exc()}", guild)
            await reply('card_error')
        finally:
            self._pending_cards.discard(pending_key)

    async def _get_thread(self, message: discord.Message, year: int) -> discord.Thread:
        thread = message.guild.get_thread(message.id)
        if thread is None:
            try:
                thread = await self.bot.fetch_channel(message.id)
            except discord.NotFound:
                return await message.create_thread(name=self.bot.t('wrapped.thread_name', message.guild.id, year=year),
                                                   auto_archive_duration=THREAD_ARCHIVE_MINUTES)
        if thread.archived and not thread.locked:
            await thread.edit(archived=False)
        return thread

    # ------------------------------------------------------------------ cards

    async def _render_user_card(self, guild: discord.Guild, member: discord.Member, stats: dict, run: dict) -> bytes:
        gid, year = guild.id, run['year']
        t = lambda key, **kw: self.bot.t(f'wrapped.card.{key}', gid, **kw)
        num = lambda n: self._num(n, gid)
        start, end = self._period(run, self._tz(gid))

        stats_col: AsyncCollection = await self.bot.mongo.get_collection(gid, 'wrapped_stats')
        rank = await stats_col.count_documents({'year': year, 'messages': {'$gt': stats['messages']}}) + 1
        total = await stats_col.count_documents({'year': year})
        star_posts, stars = await self._starboard_stats(gid, member.id, start, end)
        quoted, submitted = await self._quote_stats(gid, member, start, end)
        badge = pick_badge(stats, stars)

        partners = Counter()
        for uid, n in [*stats.get('replies_to', []), *stats.get('mentions', [])]:
            partners[uid] += n
        best_friend = await self._display_name(guild, partners.most_common(1)[0][0]) if partners else '—'

        hours, weekdays, months = stats['hours'], stats['weekdays'], stats['months']
        data = CardData(
            header=t('header', guild=guild.name, year=year),
            title=member.display_name,
            subtitle=t('rank', rank=rank, total=total, days=stats.get('active_days', 0)),
            avatar=await self._read_asset(member.display_avatar),
            hero_value=num(stats['messages']),
            hero_label=t('messages_label'),
            list_title=t('top_channels'),
            list_items=[(self._channel_name(guild, cid), num(n)) for cid, n in stats.get('channels', [])[:3]],
            tiles=[
                Tile(t('words'), num(stats['words'])),
                Tile(t('attachments'), num(stats['attachments'])),
                Tile(t('reactions'), num(stats['reactions_received'])),
                Tile(t('peak_hour'), f"{_argmax(hours):02d}:00"),
                Tile(t('favorite_day'), self._weekday(_argmax(weekdays), gid)),
                Tile(t('favorite_month'), self._month(_argmax(months) + 1, gid).capitalize()),
                Tile(t('streak'), t('streak_value', days=stats.get('longest_streak', 0))),
                Tile(t('best_friend'), best_friend),
                Tile(t('top_emoji'), self._emoji_text(stats.get('emoji', []))),
            ],
            extras=t('extras', stars=num(stars), posts=num(star_posts), quoted=num(quoted), submitted=num(submitted)),
            banner_title=self.bot.t(f'wrapped.badges.{badge}.title', gid),
            banner_text=self.bot.t(f'wrapped.badges.{badge}.description', gid),
            footer=self._period_text(start, end, gid),
            accent=self._accent(gid),
            fonts=self._fonts(gid),
        )
        return await asyncio.to_thread(render_card, data)

    async def _render_server_card(self, guild: discord.Guild, run: dict) -> bytes:
        gid, year, server = guild.id, run['year'], run['server']
        t = lambda key, **kw: self.bot.t(f'wrapped.card.{key}', gid, **kw)
        num = lambda n: self._num(n, gid)
        start, end = self._period(run, self._tz(gid))

        top_members = [(await self._display_name(guild, uid), num(n)) for uid, n in server.get('top_members', [])[:5]]
        busiest = server.get('busiest_day')
        busiest_text = self._date(date.fromisoformat(busiest[0]), gid) if busiest else '—'
        top_channels = server.get('top_channels', [])
        if top_channels:
            banner_title = self._channel_name(guild, top_channels[0][0])
            banner_text = t('server_banner', messages=num(top_channels[0][1]))
        else:
            banner_title, banner_text = guild.name, ''

        data = CardData(
            header=t('header', guild=guild.name, year=year),
            title=guild.name,
            subtitle=t('server_subtitle', year=year),
            avatar=await self._read_asset(guild.icon),
            hero_value=num(server['total_messages']),
            hero_label=t('messages_label'),
            list_title=t('top_members'),
            list_items=top_members,
            tiles=[
                Tile(t('active_members'), num(server['active_members'])),
                Tile(t('words'), num(server['total_words'])),
                Tile(t('attachments'), num(server['total_attachments'])),
                Tile(t('busiest_day'), busiest_text),
                Tile(t('peak_hour'), f"{_argmax(server['hours']):02d}:00"),
                Tile(t('favorite_day'), self._weekday(_argmax(server['weekdays']), gid)),
                Tile(t('reactions'), num(server['total_reactions'])),
                Tile(t('channels'), num(server['channel_count'])),
                Tile(t('top_emoji'), self._emoji_text(server.get('top_emoji', []))),
            ],
            extras='',
            banner_title=banner_title,
            banner_text=banner_text,
            footer=self._period_text(start, end, gid),
            accent=self._accent(gid),
            fonts=self._fonts(gid),
        )
        return await asyncio.to_thread(render_card, data)

    async def _starboard_stats(self, gid: int, user_id: int, start: datetime, end: datetime) -> tuple[int, int]:
        """(posts, stars) on the starboard for messages sent during the period."""
        collection: AsyncCollection = await self.bot.mongo.get_collection(gid, 'starboard')
        posts = stars = 0
        async for entry in collection.find({'author_id': {'$in': [user_id, str(user_id)]}}):
            try:
                sent = discord.utils.snowflake_time(int(entry['original_message_id']))
            except (KeyError, ValueError, TypeError):
                continue
            if start <= sent < end:
                posts += 1
                stars += entry.get('star_count') or 0
        return posts, stars

    async def _quote_stats(self, gid: int, member: discord.Member, start: datetime, end: datetime) -> tuple[int, int]:
        """(quotes attributed to the member, quotes they submitted) during the period."""
        collection: AsyncCollection = await self.bot.mongo.get_collection(gid, 'quotes')
        names = {n.lower() for n in (member.name, member.display_name, member.global_name) if n}
        mentions = (f'<@{member.id}>', f'<@!{member.id}>')
        quoted = submitted = 0
        query = {'timestamp': {'$gte': int(start.timestamp() * 1000), '$lt': int(end.timestamp() * 1000)}}
        async for quote in collection.find(query):
            if quote.get('submitted_by_id') == str(member.id):
                submitted += 1
            author = quote.get('author', '')
            if any(m in author for m in mentions) or author.strip().lower() in names:
                quoted += 1
        return quoted, submitted

    # ------------------------------------------------------------------ helpers

    def _tz(self, gid: int) -> tzinfo:
        try:
            return ZoneInfo(self.config.get('timezone', gid) or 'UTC')
        except (ZoneInfoNotFoundError, ValueError):
            return timezone.utc

    def _accent(self, gid: int) -> tuple[int, int, int]:
        return hex_to_rgb(self.config.get('accentColor', gid))

    def _fonts(self, gid: int) -> Fonts:
        return Fonts(self.config.get('fontPathRegular', gid), self.config.get('fontPathBold', gid),
                     self.config.get('fontPathBlack', gid))

    @staticmethod
    def _period(run: dict, tz: tzinfo) -> tuple[datetime, datetime]:
        return _aware(run['period_start']).astimezone(tz), _aware(run['period_end']).astimezone(tz)

    def _num(self, n: int, gid: int) -> str:
        return f"{n:,}".replace(',', self.bot.t('wrapped.thousands_separator', gid))

    def _weekday(self, index: int, gid: int) -> str:
        return self.bot.t(f'wrapped.weekdays.{WEEKDAYS[index]}', gid)

    def _month(self, month: int, gid: int) -> str:
        return self.bot.t(f'wrapped.months.{MONTHS[month - 1]}', gid)

    def _date(self, d: date, gid: int) -> str:
        return self.bot.t('wrapped.date_format', gid, day=d.day, month=self._month(d.month, gid), year=d.year)

    def _period_text(self, start: datetime, end: datetime, gid: int) -> str:
        # The end bound is exclusive (e.g. Jan 1 00:00 of the next year), so show the day before it.
        last = (end - timedelta(seconds=1)).date()
        return self.bot.t('wrapped.card.footer', gid, start=self._date(start.date(), gid), end=self._date(last, gid))

    def _channel_name(self, guild: discord.Guild, channel_id) -> str:
        channel = guild.get_channel_or_thread(int(channel_id))
        return f'#{channel.name}' if channel else self.bot.t('wrapped.deleted_channel', guild.id)

    async def _display_name(self, guild: discord.Guild, user_id) -> str:
        uid = int(user_id)
        member = guild.get_member(uid)
        if member is None:
            try:
                member = await guild.fetch_member(uid)
            except discord.HTTPException:
                member = self.bot.get_user(uid)
        return member.display_name if member else self.bot.t('wrapped.unknown_user', guild.id)

    def _emoji_text(self, pairs: list) -> str:
        # Custom emoji the bot can't see (deleted, or from servers it isn't in) would render as raw IDs.
        shown = []
        for value, _count in pairs:
            match = CUSTOM_EMOJI_ID.fullmatch(value)
            if match and self.bot.get_emoji(int(match.group(1))) is None:
                continue
            shown.append(value)
            if len(shown) == 3:
                break
        return ' '.join(shown) or '—'

    @staticmethod
    async def _read_asset(asset: discord.Asset | None) -> bytes | None:
        if asset is None:
            return None
        try:
            return await asset.replace(size=256, format='png').read()
        except (discord.HTTPException, discord.InvalidArgument, ValueError):
            return None


def setup(bot):
    bot.add_cog(Wrapped(bot))
