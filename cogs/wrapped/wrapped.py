import asyncio
import io
import math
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
from cogs.quotes.quotes import _resolve_discord_mentions
from .wrapped_image import CREAM, SKY, YELLOW, CardData, Fonts, Stat, TopMessage, render_card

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


def average_hour(hours: list[int]) -> float | None:
    """Circular mean of the hour histogram (so 23:00 and 01:00 average to midnight, not noon)."""
    x = sum(n * math.cos(2 * math.pi * (h + 0.5) / 24) for h, n in enumerate(hours))
    y = sum(n * math.sin(2 * math.pi * (h + 0.5) / 24) for h, n in enumerate(hours))
    if not sum(hours) or math.hypot(x, y) < 1e-6 * sum(hours):
        return None
    return (math.atan2(y, x) % (2 * math.pi)) / (2 * math.pi) * 24


def _clock(hour: float) -> str:
    minutes = round(hour * 60) % (24 * 60)
    return f'{minutes // 60:02d}:{minutes % 60:02d}'


def _aware(value: datetime) -> datetime:
    # pymongo returns naive UTC datetimes
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


class Wrapped(BaseCog):
    def __init__(self, bot: FriendlyFire):
        super().__init__(bot, 'wrapped', {
            'timezone': 'UTC',
            'excludedChannels': [],
            'accentColor': '#FFD23F',
            'fontPathDisplay': 'assets/fonts/Unbounded-Variable.ttf',
            'fontPathBody': 'assets/fonts/SpaceGrotesk-Variable.ttf',
            'fontPathName': 'assets/fonts/Archivo-Variable.ttf',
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

    @wrappedGroup.command(name="crawl", description="Read the year's messages and save the Wrapped stats (progress shows in this channel)")
    @option(name="year", description="Year to recap (defaults to the current year)", required=False, input_type=int, min_value=2015)
    async def crawl(self, ctx: discord.ApplicationContext, year: int = None):
        gid = ctx.guild_id
        self.log(f"Wrapped crawl issued by {ctx.author.name} in #{ctx.channel.name}. year={year}", ctx.guild)

        # Quick checks first, answered privately; the public reply below becomes the progress message.
        if gid in self._crawls:
            await ctx.respond(self.bot.t('wrapped.already_running', gid), ephemeral=True)
            return

        tz = self._tz(gid)
        now = datetime.now(tz)
        year = year or now.year
        if year > now.year:
            await ctx.respond(self.bot.t('wrapped.invalid_year', gid, year=year), ephemeral=True)
            return
        start = datetime(year, 1, 1, tzinfo=tz)
        end = min(datetime(year + 1, 1, 1, tzinfo=tz), now)

        await ctx.respond(self.bot.t('wrapped.progress_starting', gid, year=year))
        reply = await ctx.interaction.original_response()
        # Interaction tokens expire after 15 minutes and a crawl can take hours, so edit the reply
        # through the channel (as the bot's own message) rather than through the interaction.
        progress = ctx.channel.get_partial_message(reply.id)

        task = asyncio.create_task(self._crawl(ctx.guild, progress, year, start, end))
        self._crawls[gid] = task
        task.add_done_callback(lambda _t, g=gid: self._crawls.pop(g, None))

    @wrappedGroup.command(name="post", description="Post the Wrapped button in this channel, using the last crawl")
    @option(name="year", description="Year to post (defaults to the latest crawled year)", required=False, input_type=int)
    async def post(self, ctx: discord.ApplicationContext, year: int = None):
        await ctx.defer(ephemeral=True)
        gid = ctx.guild_id
        self.log(f"Wrapped post issued by {ctx.author.name} in #{ctx.channel.name}. year={year}", ctx.guild)

        if gid in self._crawls:
            await ctx.respond(self.bot.t('wrapped.crawl_in_progress', gid))
            return
        runs: AsyncCollection = await self.bot.mongo.get_collection(gid, 'wrapped_runs')
        if year is not None:
            run = await runs.find_one({'year': year})
        else:
            run = await runs.find_one({}, sort=[('year', -1)])
        if not run:
            await ctx.respond(self.bot.t('wrapped.no_data', gid))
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

    async def _crawl(self, guild: discord.Guild, progress: discord.PartialMessage, year: int, start: datetime, end: datetime):
        gid = guild.id

        async def on_progress(done: int, total: int, name: str, scanned: int):
            text = self.bot.t('wrapped.progress', gid, year=year, done=done, total=total,
                              channel=name or '…', messages=self._num(scanned, gid))
            try:
                await progress.edit(content=text)
            except discord.HTTPException:
                pass

        excluded = {int(c) for c in self.config.get('excludedChannels', gid) or [] if str(c).isdigit()}
        crawler = WrappedCrawler(guild, start, end, self._tz(gid), excluded, on_progress, lambda m: self.log(m, guild))
        try:
            began = datetime.now(timezone.utc)
            result = await crawler.run()
            docs = result.user_documents(year)
            server = result.server_summary()
            self.log(f"Wrapped crawl done in {datetime.now(timezone.utc) - began}: "
                     f"{crawler.scanned} messages scanned, {len(docs)} members", guild)
            # Shielded so a late /wrapped cancel can't leave the stats half-replaced.
            await asyncio.shield(self._save_run(gid, year, start, end, docs, server))

            if not docs:
                await progress.edit(content=self.bot.t('wrapped.progress_empty', gid, year=year))
                return
            await progress.edit(content=self.bot.t('wrapped.progress_done', gid, year=year,
                                                   messages=self._num(server['total_messages'], gid),
                                                   members=self._num(server['active_members'], gid),
                                                   channels=self._num(server['channel_count'], gid)))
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

    async def _save_run(self, gid: int, year: int, start: datetime, end: datetime, docs: list[dict], server: dict):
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

        # The server card is the announcement's big image; if it fails to render, post without it.
        file = None
        try:
            image = await self._render_server_card(guild, run)
            file = discord.File(io.BytesIO(image), filename='wrapped-server.png')
            embed.set_image(url='attachment://wrapped-server.png')
        except Exception as e:
            self.log(f"Failed to render server Wrapped card: {e!r}\n{traceback.format_exc()}", guild)

        message = await channel.send(embed=embed, file=file, view=WrappedView(self, gid))
        await runs.update_one({'_id': run['_id']}, {'$addToSet': {'message_ids': str(message.id)}})
        # Personal cards are posted in this thread when members click the button.
        await message.create_thread(name=self.bot.t('wrapped.thread_name', gid, year=year),
                                    auto_archive_duration=THREAD_ARCHIVE_MINUTES)
        self.log(f"Posted Wrapped {year} message in #{channel.name}", guild)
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
        star_posts, stars, top_stars = await self._starboard_stats(gid, start, end, member.id)
        submitted = await self._quotes_submitted(gid, start, end, member.id)
        badge = pick_badge(stats, stars)

        partners = Counter()
        for uid, n in [*stats.get('replies_to', []), *stats.get('mentions', [])]:
            partners[uid] += n
        best_friend = await self._display_name(guild, partners.most_common(1)[0][0]) if partners else '—'
        channels = stats.get('channels', [])

        data = CardData(
            **self._card_common(guild, run, stats['months'], stats['hours']),
            avatar=await self._read_asset(member.display_avatar),
            initial=member.display_name[:1],
            name=t('name', name=member.display_name),
            subtitle=t('subtitle'),
            hero=num(stats['messages']),
            rank=[(t('rank_before'), False), (t('rank_pill', rank=rank, total=total), True), (t('rank_after'), False)],
            stats=[
                Stat(t('words'), num(stats['words'])),
                Stat(t('reactions'), num(stats['reactions_received'])),
                Stat(t('streak'), t('streak_value', days=stats.get('longest_streak', 0))),
                Stat(t('best_friend'), best_friend),
                Stat(t('home'), self._channel_name(guild, channels[0][0]) if channels else '—'),
                Stat(t('top_emoji'), self._emoji_text(stats.get('emoji', [])) or '—'),
                Stat(t('starboarded'), t('starboarded_value', posts=num(star_posts))),
                Stat(t('top_starred'), t('top_starred_value', stars=num(top_stars)) if star_posts else '—'),
                Stat(t('quotes_sent'), num(submitted)),
            ],
            badge_title=self.bot.t(f'wrapped.badges.{badge}.title', gid),
            badge_text=self.bot.t(f'wrapped.badges.{badge}.description', gid),
            year_label=t('year_label'),
            day_label=t('day_label'),
            top_message=await self._top_message(guild, stats.get('top_message'), 'most_reacted', with_author=False),
        )
        return await asyncio.to_thread(render_card, data)

    async def _render_server_card(self, guild: discord.Guild, run: dict) -> bytes:
        gid, server = guild.id, run['server']
        t = lambda key, **kw: self.bot.t(f'wrapped.card.{key}', gid, **kw)
        num = lambda n: self._num(n, gid)
        start, end = self._period(run, self._tz(gid))

        star_posts, _stars, top_stars = await self._starboard_stats(gid, start, end)
        submitted = await self._quotes_submitted(gid, start, end)
        top_members = server.get('top_members', [])
        busiest = server.get('busiest_day')
        channels = server.get('top_channels', [])
        if top_members:
            badge_title = t('mvp_title', name=await self._display_name(guild, top_members[0][0]))
            badge_text = t('mvp_text', messages=num(top_members[0][1]))
        else:
            badge_title, badge_text = '', ''

        data = CardData(
            **self._card_common(guild, run, server.get('months') or [0] * 12, server['hours']),
            avatar=await self._read_asset(guild.icon),
            initial=guild.name[:1],
            name=t('name', name=guild.name),
            subtitle=t('server_subtitle'),
            hero=num(server['total_messages']),
            rank=[(t('server_rank_before'), False),
                  (t('server_rank_pill', members=num(server['active_members'])), True),
                  (t('server_rank_after', channels=num(server['channel_count'])), False)],
            stats=[
                Stat(t('words'), num(server['total_words'])),
                Stat(t('reactions'), num(server['total_reactions'])),
                Stat(t('attachments'), num(server['total_attachments'])),
                Stat(t('busiest_day'), self._date(date.fromisoformat(busiest[0]), gid) if busiest else '—'),
                Stat(t('top_channel'), self._channel_name(guild, channels[0][0]) if channels else '—'),
                Stat(t('top_emoji'), self._emoji_text(server.get('top_emoji', [])) or '—'),
                Stat(t('starboarded'), t('starboarded_value', posts=num(star_posts))),
                Stat(t('top_starred'), t('top_starred_value', stars=num(top_stars)) if star_posts else '—'),
                Stat(t('quotes_sent'), num(submitted)),
            ],
            badge_title=badge_title,
            badge_text=badge_text,
            year_label=t('server_year_label'),
            day_label=t('server_day_label'),
            top_message=await self._top_message(guild, server.get('top_message'), 'most_reacted', with_author=True),
        )
        return await asyncio.to_thread(render_card, data)

    def _card_common(self, guild: discord.Guild, run: dict, months: list[int], hours: list[int]) -> dict:
        """CardData fields both cards share: fonts, branding and the two charts' notes."""
        gid = guild.id
        t = lambda key, **kw: self.bot.t(f'wrapped.card.{key}', gid, **kw)
        edition = t('edition', yy=f"{run['year'] % 100:02d}")
        peak_month = _argmax(months)
        peak_hour = _argmax(hours)
        avg = average_hour(hours)
        day_note = [(t('peak_at', time=f'{peak_hour:02d}:00'), CREAM)]
        if avg is not None:
            day_note = [(t('average_at'), CREAM), (_clock(avg), SKY), (t('peak_sep'), CREAM)] + day_note
        return {
            'fonts': self._fonts(gid),
            'footer': (guild.name, edition),
            'watermark': (guild.name.upper(), edition.upper()),
            'month_labels': [self._month(m, gid)[:1].upper() for m in range(1, 13)],
            'monthly': months,
            'year_note': [(t('hottest_month'), CREAM), (self._month(peak_month + 1, gid).capitalize(), YELLOW)],
            'peak_value': self._num(months[peak_month], gid),
            'peak_unit': t('peak_unit'),
            'hours': hours,
            'avg_hour': avg,
            'day_note': day_note,
        }

    async def _top_message(self, guild: discord.Guild, message: dict | None, label_key: str,
                           with_author: bool) -> TopMessage | None:
        if not message:
            return None
        gid = guild.id
        t = lambda key, **kw: self.bot.t(f'wrapped.card.{key}', gid, **kw)
        excerpt = message.get('excerpt') or ''
        text = await _resolve_discord_mentions(excerpt, guild) if excerpt else t('attachment_only')
        meta = [self._channel_name(guild, message['channel_id']), self._date(date.fromisoformat(message['date']), gid)]
        if with_author and message.get('author_id'):
            meta.insert(0, await self._display_name(guild, message['author_id']))
        return TopMessage(
            label=t(label_key),
            text=text,
            meta=' · '.join(meta),
            count=self._num(message['count'], gid),
            count_label=t('reactions_label'),
            emoji=self._emoji_text([[e, 0] for e in message.get('emoji', [])]),
        )

    async def _starboard_stats(self, gid: int, start: datetime, end: datetime,
                               user_id: int | None = None) -> tuple[int, int, int]:
        """(posts, total stars, best post's stars) on the starboard for messages sent during the period."""
        collection: AsyncCollection = await self.bot.mongo.get_collection(gid, 'starboard')
        query = {'author_id': {'$in': [user_id, str(user_id)]}} if user_id is not None else {}
        posts = stars = top = 0
        async for entry in collection.find(query):
            try:
                sent = discord.utils.snowflake_time(int(entry['original_message_id']))
            except (KeyError, ValueError, TypeError):
                continue
            if start <= sent < end:
                count = entry.get('star_count') or 0
                posts += 1
                stars += count
                top = max(top, count)
        return posts, stars, top

    async def _quotes_submitted(self, gid: int, start: datetime, end: datetime, user_id: int | None = None) -> int:
        collection: AsyncCollection = await self.bot.mongo.get_collection(gid, 'quotes')
        query = {'timestamp': {'$gte': int(start.timestamp() * 1000), '$lt': int(end.timestamp() * 1000)}}
        if user_id is not None:
            query['submitted_by_id'] = str(user_id)
        return await collection.count_documents(query)

    # ------------------------------------------------------------------ helpers

    def _tz(self, gid: int) -> tzinfo:
        try:
            return ZoneInfo(self.config.get('timezone', gid) or 'UTC')
        except (ZoneInfoNotFoundError, ValueError):
            return timezone.utc

    def _accent(self, gid: int) -> tuple[int, int, int]:
        value = (self.config.get('accentColor', gid) or '').lstrip('#')
        try:
            return tuple(int(value[i:i + 2], 16) for i in (0, 2, 4))
        except ValueError:
            return YELLOW

    def _fonts(self, gid: int) -> Fonts:
        return Fonts(self.config.get('fontPathDisplay', gid), self.config.get('fontPathBody', gid),
                     self.config.get('fontPathName', gid))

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
        return self.bot.t('wrapped.embed_footer', gid, start=self._date(start.date(), gid), end=self._date(last, gid))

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
        """Up to 3 emoji, space separated ('' when none can be shown)."""
        # Custom emoji the bot can't see (deleted, or from servers it isn't in) would render as raw IDs.
        shown = []
        for value, _count in pairs:
            match = CUSTOM_EMOJI_ID.fullmatch(value)
            if match and self.bot.get_emoji(int(match.group(1))) is None:
                continue
            shown.append(value)
            if len(shown) == 3:
                break
        return ' '.join(shown)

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
