import asyncio
import colorsys
import io
import math
import re
import time
import traceback
from bisect import bisect_left, bisect_right
from collections import Counter
from datetime import date, datetime, timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import discord
from discord import option
from discord.commands import default_permissions
from discord.ext import commands
from pymongo.asynchronous.collection import AsyncCollection

from src import FriendlyFire, BaseCog
from .crawler import WrappedCrawler
from .views import WrappedView
from cogs.quotes.quotes import _resolve_discord_mentions
from .wrapped_image import (CREAM, SKY, YELLOW, CardData, Fonts, PodiumEntry, ServerCardData, Stat, TopMessage,
                            render_card, render_server_card)

WEEKDAYS = ['monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday']
MONTHS = ['january', 'february', 'march', 'april', 'may', 'june', 'july',
          'august', 'september', 'october', 'november', 'december']
NIGHT_HOURS = (22, 23, 0, 1, 2, 3, 4)
MORNING_HOURS = (5, 6, 7, 8)
MIN_MESSAGES_FOR_BADGE = 20
# Badges are relative: each member gets the one where they stand out most from the rest of the
# server. (badge, metric, floor): a member can only get a badge with a metric at or above its floor,
# which keeps each badge's text true ("over 40 % at night", "a month or more") and stops a tiny value
# from winning on a quiet server. Earlier rules win ties.
BADGE_RULES = [
    ('starboard_legend', 'stars', 5),       # stars received on starboarded messages
    ('quotes_spy', 'quotes', 3),            # quotes submitted
    ('streak_master', 'streak', 30),        # longest run of consecutive active days
    ('night_owl', 'night', 0.4),            # share of messages sent 22:00-04:59
    ('early_bird', 'morning', 0.1),         # share of messages sent 05:00-08:59
    ('novelist', 'words', 12),              # words per message
    ('media_maven', 'media', 0.1),          # attachments per message
    ('emoji_enthusiast', 'emoji', 0.25),    # emoji per message
    ('social_butterfly', 'partners', 8),    # different people replied to or mentioned
]
RATIO_METRICS = ('night', 'morning', 'words', 'media', 'emoji')  # only for members with enough messages
STANDOUT = 0.75  # a badge needs the member in the server's top quarter for it
SPREAD_SLACK = 1  # among the k most active members, a badge is given at most ceil(k / badges) + this
THREAD_ARCHIVE_MINUTES = 10080  # one week
CUSTOM_EMOJI_ID = re.compile(r'<a?:\w+:(\d+)>')
MESSAGE_REF = re.compile(r'(?:channels/\d+/\d+/)?(\d{15,25})/?$')  # a message link or a bare message id


def badge_metrics(stats: dict, stars: int, quotes: int) -> dict:
    """The values the badges compare. Ratios are left out below MIN_MESSAGES_FOR_BADGE messages, where
    a couple of messages would swing them."""
    messages = stats.get('messages', 0)
    metrics = {'messages': messages, 'stars': stars, 'quotes': quotes, 'streak': stats.get('longest_streak', 0),
               'partners': stats.get('partners', 0)}
    if messages >= MIN_MESSAGES_FOR_BADGE:
        hours = stats.get('hours') or [0] * 24
        metrics.update(
            night=sum(hours[h] for h in NIGHT_HOURS) / messages,
            morning=sum(hours[h] for h in MORNING_HOURS) / messages,
            words=stats.get('words', 0) / messages,
            media=stats.get('attachments', 0) / messages,
            emoji=stats.get('emoji_total', 0) / messages,
        )
    return metrics


def assign_badges(population: dict[str, dict]) -> dict[str, str]:
    """Every member's badge (user id -> badge), from their badge_metrics.

    A badge's score is the member's percentile on its metric among the other members who have it
    (0 = the lowest, 1 = the highest, ties count half; alone on a metric = 1). A member qualifies for a
    badge with a score of at least STANDOUT and a value at or above the badge's floor.

    Badges are then handed out most active member first (by messages), each member taking their
    best-scoring badge that isn't already too common among the members before them: among the k most
    active, a badge is given at most ceil(k / B) + SPREAD_SLACK times, B being how many badges anyone
    qualifies for. Without this, the badges that grow with activity (people talked to, streak, stars,
    quotes) would all go to the biggest posters. Earlier rules win ties; no badge left: 'regular'."""
    ranked = {metric: sorted(m[metric] for m in population.values() if m.get(metric) is not None)
              for _, metric, _ in BADGE_RULES}

    def score(metric, value):
        values = ranked[metric]
        below = bisect_left(values, value)
        equal = bisect_right(values, value) - below - 1  # minus the member themself
        others = len(values) - 1
        return (below + 0.5 * equal) / others if others else 1.0

    candidates = {}
    for uid, mine in population.items():
        options = []
        for order, (badge, metric, floor) in enumerate(BADGE_RULES):
            value = mine.get(metric)
            if value is not None and value >= floor:
                s = score(metric, value)
                if s >= STANDOUT:
                    options.append((s, -order, badge))
        candidates[uid] = sorted(options, reverse=True)  # best score first, earlier rule on ties

    kinds = max(1, len({badge for options in candidates.values() for _, _, badge in options}))
    given, badges = Counter(), {}
    by_activity = sorted(population, key=lambda uid: (-population[uid].get('messages', 0), uid))
    for k, uid in enumerate(by_activity, start=1):
        cap = math.ceil(k / kinds) + SPREAD_SLACK
        badges[uid] = next((badge for _, _, badge in candidates[uid] if given[badge] < cap), 'regular')
        if badges[uid] != 'regular':
            given[badges[uid]] += 1
    return badges


def _argmax(values: list[int]) -> int:
    return max(range(len(values)), key=values.__getitem__)


def average_hour(hours: list[int]) -> float | None:
    """Circular mean of the hour histogram (so 23:00 and 01:00 average to midnight, not noon)."""
    x = sum(n * math.cos(2 * math.pi * (h + 0.5) / 24) for h, n in enumerate(hours))
    y = sum(n * math.sin(2 * math.pi * (h + 0.5) / 24) for h, n in enumerate(hours))
    if not sum(hours) or math.hypot(x, y) < 1e-6 * sum(hours):
        return None
    return (math.atan2(y, x) % (2 * math.pi)) / (2 * math.pi) * 24


def readable_name_color(rgb: tuple[int, int, int]) -> tuple[int, int, int]:
    """A role colour as Discord shows it, lifted just enough to stay readable on the card's dark
    background (a navy role would otherwise vanish). Hue and saturation are kept."""
    h, l, s = colorsys.rgb_to_hls(*(c / 255 for c in rgb))
    if l >= 0.6:
        return rgb
    return tuple(round(v * 255) for v in colorsys.hls_to_rgb(h, 0.6, s))


def _chunks(lines: list[str], limit: int = 1900):
    """Join lines into messages under Discord's 2000 characters, never splitting a line."""
    chunk = ''
    for line in lines:
        if chunk and len(chunk) + 1 + len(line) > limit:
            yield chunk
            chunk = ''
        chunk = f'{chunk}\n{line}' if chunk else line[:limit]
    if chunk:
        yield chunk


def _clock(hour: float) -> str:
    minutes = round(hour * 60) % (24 * 60)
    return f'{minutes // 60:02d}:{minutes % 60:02d}'


def _aware(value: datetime) -> datetime:
    # pymongo returns naive UTC datetimes
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


class CrawlStatus:
    """The crawl's private progress reply. Discord only lets the bot edit an ephemeral reply through the
    interaction, and only for 15 minutes, while a crawl can take much longer: past that, progress stops
    updating and the final result (done, cancelled, failed) is sent by DM instead, so it is never lost."""
    EDIT_WINDOW = 14 * 60  # seconds: a margin under Discord's 15 minutes

    def __init__(self, interaction: discord.Interaction, user: discord.abc.User):
        self.interaction = interaction
        self.user = user
        self.started = time.monotonic()

    def _editable(self) -> bool:
        return time.monotonic() - self.started < self.EDIT_WINDOW

    async def update(self, content: str):
        """Progress: best effort, dropped once the reply can no longer be edited."""
        if self._editable():
            try:
                await self.interaction.edit_original_response(content=content)
            except discord.HTTPException:
                pass

    async def finish(self, content: str):
        """The final result: in the reply while it can be edited, else by DM."""
        if self._editable():
            try:
                await self.interaction.edit_original_response(content=content)
                return
            except discord.HTTPException:
                pass
        try:
            await self.user.send(content)
        except discord.HTTPException:
            pass


class Wrapped(BaseCog):
    def __init__(self, bot: FriendlyFire):
        super().__init__(bot, 'wrapped', {
            'timezone': 'UTC',
            'excludedChannels': [],
            'excludedMessages': [],
            'accentColor': '#FFD23F',
            'roleNameColor': True,
            'fontPathDisplay': 'assets/fonts/Unbounded-Variable.ttf',
            'fontPathBody': 'assets/fonts/SpaceGrotesk-Variable.ttf',
            'fontPathName': 'assets/fonts/Archivo-Variable.ttf',
        })
        self._crawls: dict[int, asyncio.Task] = {}
        self._pending_cards: set[tuple[int, int]] = set()
        self._reviews: set[int] = set()
        self._emoji_exists: dict[int, bool] = {}  # custom emoji id -> its picture is on Discord's CDN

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

    @wrappedGroup.command(name="crawl", description="Read the year's messages and save the Wrapped stats (progress shown only to you)")
    @option(name="year", description="Year to recap (defaults to the current year)", required=False, input_type=int, min_value=2015)
    async def crawl(self, ctx: discord.ApplicationContext, year: int = None):
        gid = ctx.guild_id
        self.log(f"Wrapped crawl issued by {ctx.author.name} in #{ctx.channel.name}. year={year}", ctx.guild)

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

        # Progress is a private reply; see CrawlStatus for crawls longer than Discord lets it be edited.
        await ctx.respond(self.bot.t('wrapped.progress_starting', gid, year=year), ephemeral=True)
        status = CrawlStatus(ctx.interaction, ctx.author)

        task = asyncio.create_task(self._crawl(ctx.guild, status, year, start, end))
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

    @wrappedGroup.command(name="exclude", description="Leave a channel out of the Wrapped, or never highlight a message")
    @option(name="channel", description="Channel to leave out of the next crawls", required=False,
            input_type=discord.abc.GuildChannel)
    @option(name="message", description="Link or ID of a message never to highlight (it still counts)", required=False,
            input_type=str)
    async def exclude(self, ctx: discord.ApplicationContext, channel: discord.abc.GuildChannel = None,
                      message: str = None):
        await ctx.defer(ephemeral=True)
        await ctx.respond(await self._set_exclusion(ctx, channel, message, excluded=True))

    @wrappedGroup.command(name="include", description="Bring back a channel, or let a message be highlighted again")
    @option(name="channel", description="Channel to crawl again", required=False, input_type=discord.abc.GuildChannel)
    @option(name="message", description="Link or ID of a message that can be highlighted again", required=False,
            input_type=str)
    async def include(self, ctx: discord.ApplicationContext, channel: discord.abc.GuildChannel = None,
                      message: str = None):
        await ctx.defer(ephemeral=True)
        await ctx.respond(await self._set_exclusion(ctx, channel, message, excluded=False))

    @wrappedGroup.command(name="exclusions", description="List the excluded channels and the messages never highlighted")
    async def exclusions(self, ctx: discord.ApplicationContext):
        await ctx.defer(ephemeral=True)
        gid = ctx.guild_id
        channels = [f'<#{c}>' for c in self.config.get('excludedChannels', gid) or [] if str(c).isdigit()]
        messages = [f'`{m}`' for m in self.config.get('excludedMessages', gid) or []]
        if not channels and not messages:
            await ctx.respond(self.bot.t('wrapped.exclusions_empty', gid))
            return
        await ctx.respond(self.bot.t('wrapped.exclusions_list', gid, channels=', '.join(channels) or '—',
                                     messages=', '.join(messages) or '—'))

    @commands.message_command(name="Hide from Wrapped highlights", name_localizations={"fr": "Ne pas mettre en avant"},
                              contexts={discord.InteractionContextType.guild})
    @default_permissions(administrator=True)
    async def exclude_message_command(self, ctx: discord.ApplicationContext, message: discord.Message):
        await ctx.defer(ephemeral=True)
        await ctx.respond(await self._set_exclusion(ctx, None, str(message.id), excluded=True))

    @wrappedGroup.command(name="review", description="Get the Wrapped cards, all their stats and top messages by DM")
    @option(name="year", description="Year to review (defaults to the latest crawled year)", required=False,
            input_type=int)
    @option(name="member", description="Only this member (defaults to everyone, plus the server card)", required=False,
            input_type=discord.Member)
    async def review(self, ctx: discord.ApplicationContext, year: int = None, member: discord.Member = None):
        await ctx.defer(ephemeral=True)
        gid = ctx.guild_id
        self.log(f"Wrapped review requested by {ctx.author.name}. year={year} member={getattr(member, 'name', None)}",
                 ctx.guild)
        if gid in self._reviews:
            await ctx.respond(self.bot.t('wrapped.review_running', gid))
            return
        runs: AsyncCollection = await self.bot.mongo.get_collection(gid, 'wrapped_runs')
        if year is not None:
            run = await runs.find_one({'year': year})
        else:
            run = await runs.find_one({}, sort=[('year', -1)])
        if not run:
            await ctx.respond(self.bot.t('wrapped.no_data', gid))
            return
        self._reviews.add(gid)
        await ctx.respond(self.bot.t('wrapped.review_started', gid))
        task = asyncio.create_task(self._send_review(ctx, run, member))
        task.add_done_callback(lambda _t, g=gid: self._reviews.discard(g))

    async def _set_exclusion(self, ctx: discord.ApplicationContext, channel, message: str | None,
                             excluded: bool) -> str:
        """Add or remove a channel and/or a message in the guild's exclusions; returns the reply."""
        gid = ctx.guild_id
        if channel is None and not message:
            return self.bot.t('wrapped.exclude_need_target', gid)
        replies = []
        if channel is not None:
            ids = [str(c) for c in self.config.get('excludedChannels', gid) or []]
            changed = self._toggle(ids, str(channel.id), excluded)
            self.config.set('excludedChannels', ids, guild_id=gid)
            key = ('excluded_channel' if excluded else 'included_channel') if changed else 'exclusion_unchanged'
            replies.append(self.bot.t(f'wrapped.{key}', gid, target=channel.mention))
        if message:
            match = MESSAGE_REF.search(message.strip())
            if not match:
                replies.append(self.bot.t('wrapped.invalid_message', gid))
            else:
                mid = match.group(1)
                ids = [str(m) for m in self.config.get('excludedMessages', gid) or []]
                changed = self._toggle(ids, mid, excluded)
                self.config.set('excludedMessages', ids, guild_id=gid)
                if changed and excluded:
                    forgotten = await self._forget_message(gid, mid)
                    replies.append(self.bot.t('wrapped.excluded_message', gid, target=f'`{mid}`', count=forgotten))
                else:
                    key = 'included_message' if changed else 'exclusion_unchanged'
                    replies.append(self.bot.t(f'wrapped.{key}', gid, target=f'`{mid}`'))
        self.log(f"Wrapped exclusions changed by {ctx.author.name}: channel={getattr(channel, 'id', None)} "
                 f"message={message} excluded={excluded}", ctx.guild)
        return '\n'.join(replies)

    @staticmethod
    def _toggle(ids: list[str], value: str, present: bool) -> bool:
        """Make `value` present in (or absent from) `ids`; True if that changed anything."""
        if present and value not in ids:
            ids.append(value)
            return True
        if not present and value in ids:
            ids.remove(value)
            return True
        return False

    async def _forget_message(self, gid: int, message_id: str) -> int:
        """Take a message that must never be highlighted off the saved Wrapped right away (the next crawls won't
        pick it anyway): it leaves every top 5, and where it was the highlighted message the next most reacted
        one takes its place (none if the crawl predates the top 5). Those members' cards can be made again.
        Returns how many members it was the highlighted message of."""
        suffix = f'/{message_id}'

        def is_it(message):
            return bool(message) and str(message.get('url') or '').endswith(suffix)

        stats: AsyncCollection = await self.bot.mongo.get_collection(gid, 'wrapped_stats')
        highlighted = 0
        async for doc in stats.find({}):
            tops = doc.get('top_messages') or []
            if not is_it(doc.get('top_message')) and not any(is_it(m) for m in tops):
                continue
            kept = [m for m in tops if not is_it(m)]
            update = {'$set': {'top_messages': kept}}
            if is_it(doc.get('top_message')):
                update['$set']['top_message'] = kept[0] if kept else None
                update['$unset'] = {'cards': ''}
                highlighted += 1
            await stats.update_one({'_id': doc['_id']}, update)

        runs: AsyncCollection = await self.bot.mongo.get_collection(gid, 'wrapped_runs')
        async for run in runs.find({}):
            server = run.get('server') or {}
            tops = server.get('top_messages') or []
            if is_it(server.get('top_message')) or any(is_it(m) for m in tops):
                kept = [m for m in tops if not is_it(m)]
                update = {'server.top_messages': kept}
                if is_it(server.get('top_message')):
                    update['server.top_message'] = kept[0] if kept else None
                await runs.update_one({'_id': run['_id']}, {'$set': update})
        return highlighted

    async def _send_review(self, ctx: discord.ApplicationContext, run: dict, only: discord.Member | None = None):
        """DM the admin the server card, then the card of every member still on the server (most active
        first), or only `only`'s card. Each card comes with a link to its highlighted message, then a message
        with all its stats and top 5 messages. Nothing is posted on the server and no card is marked as sent."""
        guild, user, gid = ctx.guild, ctx.author, ctx.guild_id
        say = lambda key, **kw: self.bot.t(f'wrapped.{key}', gid, **kw)
        stats_col: AsyncCollection = await self.bot.mongo.get_collection(gid, 'wrapped_stats')
        members = [doc async for doc in stats_col.find({'year': run['year']})]
        members.sort(key=lambda d: -d.get('messages', 0))
        ranked = list(enumerate(members, start=1))  # the rank shown on the card counts everyone
        if only is not None:
            ranked = [(rank, doc) for rank, doc in ranked if doc['user_id'] == str(only.id)]

        def link(message: dict | None) -> str:
            return say('review_link', url=message['url']) if message and message.get('url') else say('review_no_link')

        async def send_text(lines: list[str]):
            for chunk in _chunks(lines):
                await user.send(chunk)

        try:
            if only is not None and not ranked:
                await user.send(say('review_member_missing', name=only.display_name, year=run['year']))
                return
            status = await user.send(say('review_intro' if only is None else 'review_intro_member', year=run['year'],
                                         name=getattr(only, 'display_name', '')))
            if only is None:
                server_png = await self._render_server_card(guild, run)
                await user.send(f"{say('review_server')}\n{link(run['server'].get('top_message'))}",
                                file=discord.File(io.BytesIO(server_png), filename='wrapped-server.png'))
                await send_text(await self._server_details(guild, run))

            sent, left = 0, 0
            for rank, stats in ranked:
                member = only or await self._find_member(guild, int(stats['user_id']))
                if member is None:  # left the server: no card for them
                    left += 1
                    continue
                png = await self._render_user_card(guild, member, stats, run)
                badge = stats.get('badge')
                caption = say('review_card', rank=rank, name=member.display_name,
                              messages=self._count('messages', stats.get('messages', 0), gid),
                              badge=self.bot.t(f'wrapped.badges.{badge}.title', gid) if badge else '—')
                name = re.sub(r'[^\w.-]+', '_', member.name).strip('_') or stats['user_id']
                await user.send(f"{caption}\n{link(stats.get('top_message'))}",
                                file=discord.File(io.BytesIO(png), filename=f'{rank:03d}-{name}.png'))
                await send_text(await self._member_details(guild, stats, run, rank, len(members)))
                sent += 1
                if sent % 10 == 0:
                    await status.edit(content=say('review_progress', year=run['year'], done=sent))
            await status.edit(content=say('review_done', year=run['year'], sent=sent, count=left, left=left))
            self.log(f"Wrapped review sent to {user.name}: {sent} cards, {left} members who left skipped", guild)
        except discord.Forbidden:
            self.log(f"Wrapped review: cannot DM {user.name}", guild)
            try:
                await ctx.followup.send(say('review_dm_closed'), ephemeral=True)
            except discord.HTTPException:
                pass
        except Exception as e:
            self.log(f"Wrapped review failed: {e!r}\n{traceback.format_exc()}", guild)
            try:
                await user.send(say('review_failed', error=str(e)[:200]))
            except discord.HTTPException:
                pass

    async def _member_details(self, guild: discord.Guild, stats: dict, run: dict, rank: int, total: int) -> list[str]:
        """Every stat of a member's Wrapped and their top 5 messages, as lines for the review DM."""
        gid = guild.id
        rv = lambda key, **kw: self.bot.t(f'wrapped.review.{key}', gid, **kw)
        card = lambda key, **kw: self.bot.t(f'wrapped.card.{key}', gid, **kw)
        num = lambda n: self._num(n, gid)
        line = lambda label, value: rv('line', label=label, value=value)
        start, end = self._period(run, self._tz(gid))
        uid = int(stats['user_id'])
        posts, stars, top_stars = await self._starboard_stats(gid, start, end, uid)
        quotes = await self._quotes_submitted(gid, start, end, uid)
        months = stats.get('months') or [0] * 12
        hours = stats.get('hours') or [0] * 24
        avg = average_hour(hours)
        badge = stats.get('badge')
        lines = [
            rv('stats_title'),
            line(rv('messages'), f"{num(stats.get('messages', 0))} · #{rank}/{total}"),
            line(card('words'), num(stats.get('words', 0))),
            line(card('reactions'), num(stats.get('reactions_received', 0))),
            line(card('attachments'), num(stats.get('attachments', 0))),
            line(rv('emoji_sent'), num(stats.get('emoji_total', 0))),
            line(rv('active_days'), num(stats.get('active_days', 0))),
            line(card('streak'), card('streak_value', days=num(stats.get('longest_streak', 0)),
                                      count=stats.get('longest_streak', 0))),
            line(rv('partners'), num(stats.get('partners', 0))),
            line(rv('channels'), await self._ranked_text(guild, stats.get('channels'), 'channel')),
            line(rv('replied_to'), await self._ranked_text(guild, stats.get('replies_to'), 'member')),
            line(rv('mentioned'), await self._ranked_text(guild, stats.get('mentions'), 'member')),
            line(card('top_emoji'), await self._ranked_text(guild, stats.get('emoji'), 'emoji')),
            line(rv('busiest_month'), f"{self._month(_argmax(months) + 1, gid)} ({num(max(months))})" if any(months) else '—'),
            line(rv('average_time'), _clock(avg) if avg is not None else '—'),
            line(rv('peak_hour'), f'{_argmax(hours):02d}:00' if any(hours) else '—'),
            line(card('starboarded'), f"{card('starboarded_value', posts=num(posts), count=posts)} · {num(stars)} ⭐ · "
                                      f"{card('top_starred')} {num(top_stars)} ⭐"),
            line(card('quotes_sent'), num(quotes)),
            line(rv('badge'), self.bot.t(f'wrapped.badges.{badge}.title', gid) if badge else '—'),
        ]
        return lines + await self._top_lines(guild, stats.get('top_messages') or
                                             ([stats['top_message']] if stats.get('top_message') else []), False)

    async def _server_details(self, guild: discord.Guild, run: dict) -> list[str]:
        """Every stat of the server's Wrapped and its top 5 messages, as lines for the review DM."""
        gid = guild.id
        server = run['server']
        rv = lambda key, **kw: self.bot.t(f'wrapped.review.{key}', gid, **kw)
        card = lambda key, **kw: self.bot.t(f'wrapped.card.{key}', gid, **kw)
        num = lambda n: self._num(n, gid)
        line = lambda label, value: rv('line', label=label, value=value)
        start, end = self._period(run, self._tz(gid))
        posts, stars, top_stars = await self._starboard_stats(gid, start, end)
        quotes = await self._quotes_submitted(gid, start, end)
        months = server.get('months') or [0] * 12
        hours = server.get('hours') or [0] * 24
        avg = average_hour(hours)
        busiest = server.get('busiest_day')
        badges = server.get('badges') or {}
        lines = [
            rv('server_stats_title'),
            line(rv('messages'), num(server.get('total_messages', 0))),
            line(card('words'), num(server.get('total_words', 0))),
            line(card('reactions'), num(server.get('total_reactions', 0))),
            line(card('attachments'), num(server.get('total_attachments', 0))),
            line(rv('active_members'), num(server.get('active_members', 0))),
            line(rv('channels_crawled'), num(server.get('channel_count', 0))),
            line(rv('channels'), await self._ranked_text(guild, server.get('top_channels'), 'channel')),
            line(rv('top_members'), await self._ranked_text(guild, server.get('top_members'), 'member')),
            line(card('top_emoji'), await self._ranked_text(guild, server.get('top_emoji'), 'emoji')),
            line(card('busiest_day'), f"{self._date(date.fromisoformat(busiest[0]), gid)} ({num(busiest[1])})" if busiest else '—'),
            line(rv('busiest_month'), f"{self._month(_argmax(months) + 1, gid)} ({num(max(months))})" if any(months) else '—'),
            line(rv('average_time'), _clock(avg) if avg is not None else '—'),
            line(rv('peak_hour'), f'{_argmax(hours):02d}:00' if any(hours) else '—'),
            line(card('starboarded'), f"{card('starboarded_value', posts=num(posts), count=posts)} · {num(stars)} ⭐ · "
                                      f"{card('top_starred')} {num(top_stars)} ⭐"),
            line(card('quotes_sent'), num(quotes)),
            line(rv('badges'), ', '.join(f"{self.bot.t(f'wrapped.badges.{b}.title', gid)} {n}"
                                         for b, n in sorted(badges.items(), key=lambda kv: -kv[1])) or '—'),
        ]
        return lines + await self._top_lines(guild, server.get('top_messages') or
                                             ([server['top_message']] if server.get('top_message') else []), True)

    async def _ranked_text(self, guild: discord.Guild, pairs, kind: str) -> str:
        """'#general (1 200), #memes (300)' from stored [[key, count], ...] pairs."""
        parts = []
        for key, count in pairs or []:
            if kind == 'channel':
                label = self._channel_name(guild, key)
            elif kind == 'member':
                label = await self._display_name(guild, key)
            else:
                label = key
            parts.append(f'{label} ({self._num(count, guild.id)})')
        return ', '.join(parts) or '—'

    async def _top_lines(self, guild: discord.Guild, messages: list[dict], with_author: bool) -> list[str]:
        """The top 5 messages, one line each: reactions, author (server), where, when, excerpt and link."""
        gid = guild.id
        rv = lambda key, **kw: self.bot.t(f'wrapped.review.{key}', gid, **kw)
        card = lambda key, **kw: self.bot.t(f'wrapped.card.{key}', gid, **kw)
        if not messages:
            return [rv('top_title'), rv('no_top')]
        lines = [rv('top_title')]
        for i, m in enumerate(messages, start=1):
            excerpt = ' '.join((m.get('excerpt') or '').split())
            if len(excerpt) > 90:
                excerpt = excerpt[:89].rstrip() + '…'
            if not excerpt:
                excerpt = card('forwarded_only') if m.get('forwarded') and not m.get('attachments') else card('attachment_only')
            where = [self._channel_name(guild, m['channel_id']), self._date(date.fromisoformat(m['date']), gid)]
            if m.get('forwarded'):
                where.insert(0, card('forwarded'))
            if with_author and m.get('author_id'):
                where.insert(0, await self._display_name(guild, m['author_id']))
            lines.append(rv('top_line', rank=i, count=self._num(m['count'], gid),
                            label=card('reactions_label', count=m['count']), where=' · '.join(where),
                            excerpt=excerpt, url=m.get('url') or ''))
        return lines

    @staticmethod
    async def _find_member(guild: discord.Guild, uid: int) -> discord.Member | None:
        """The member if they are still on the server, else None."""
        member = guild.get_member(uid)
        if member is not None:
            return member
        try:
            return await guild.fetch_member(uid)
        except discord.HTTPException:
            return None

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

    async def _crawl(self, guild: discord.Guild, status: CrawlStatus, year: int, start: datetime, end: datetime):
        gid = guild.id

        async def on_progress(done: int, total: int, name: str, scanned: int):
            await status.update(self.bot.t('wrapped.progress', gid, year=year, done=done, total=total,
                                           channel=name or '…', messages=self._num(scanned, gid), count=scanned))

        excluded = {int(c) for c in self.config.get('excludedChannels', gid) or [] if str(c).isdigit()}
        excluded_messages = {int(m) for m in self.config.get('excludedMessages', gid) or [] if str(m).isdigit()}
        crawler = WrappedCrawler(guild, start, end, self._tz(gid), excluded, on_progress, lambda m: self.log(m, guild),
                                 excluded_messages)
        try:
            began = datetime.now(timezone.utc)
            result = await crawler.run()
            docs = result.user_documents(year)
            server = result.server_summary()
            server['badges'] = await self._assign_badges(gid, docs, start, end)
            self.log(f"Wrapped crawl done in {datetime.now(timezone.utc) - began}: "
                     f"{crawler.scanned} messages scanned, {len(docs)} members", guild)
            # Shielded so a late /wrapped cancel can't leave the stats half-replaced.
            await asyncio.shield(self._save_run(gid, year, start, end, docs, server))

            if not docs:
                await status.finish(self.bot.t('wrapped.progress_empty', gid, year=year))
                return
            await status.finish(self.bot.t('wrapped.progress_done', gid, year=year, **self._server_counts(server, gid)))
        except asyncio.CancelledError:
            self.log("Wrapped crawl cancelled", guild)
            await status.finish(self.bot.t('wrapped.progress_cancelled', gid))
            raise
        except Exception as e:
            self.log(f"Wrapped crawl failed: {e!r}\n{traceback.format_exc()}", guild)
            await status.finish(self.bot.t('wrapped.progress_failed', gid, error=str(e)[:200]))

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
            title=self.bot.t('wrapped.embed_title', gid, server_name=guild.name, year=year),
            description=self.bot.t('wrapped.embed_description', gid, year=year),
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
            content = self.bot.t('wrapped.card_content', gid, user=user.mention, year=year)
            top = stats.get('top_message')
            if top and top.get('url'):
                content += '\n' + self.bot.t('wrapped.card_link', gid, url=top['url'])
            card = await thread.send(
                content=content,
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
        badge = stats.get('badge')
        if not badge:  # crawled before badges were picked at crawl time
            population = await self._badge_population(gid, run['year'], start, end)
            badge = assign_badges(population).get(str(member.id), 'regular')

        partners = Counter()
        for uid, n in [*stats.get('replies_to', []), *stats.get('mentions', [])]:
            partners[uid] += n
        best_friend = Stat(t('best_friend'), '—')
        if partners:
            friend_id = partners.most_common(1)[0][0]
            friend = await self._find_member(guild, int(friend_id))
            name = friend.display_name if friend else await self._display_name(guild, friend_id)
            best_friend = Stat(t('best_friend'), name, face=True,
                               avatar=await self._read_asset(friend.display_avatar) if friend else None)
        channels = stats.get('channels', [])

        data = CardData(
            **self._card_common(guild, run, stats['months'], stats['hours']),
            footer=(guild.name, self._edition(run, gid)),
            watermark=(guild.name.upper(), self._edition(run, gid).upper()),
            name_color=self._name_color(member, gid),
            avatar=await self._read_asset(member.display_avatar),
            initial=member.display_name,
            name=t('name', name=member.display_name),
            subtitle=t('subtitle'),
            hero=num(stats['messages']),
            rank=[(t('rank_before', count=stats['messages']), False), (t('rank_pill', rank=rank, total=total), True), (t('rank_after'), False)],
            stats=[
                Stat(t('words'), num(stats['words'])),
                Stat(t('reactions'), num(stats['reactions_received'])),
                Stat(t('streak'), t('streak_value', days=num(stats.get('longest_streak', 0)), count=stats.get('longest_streak', 0))),
                best_friend,
                Stat(t('home'), self._channel_name(guild, channels[0][0]) if channels else '—'),
                Stat(t('top_emoji'), await self._emoji_text(stats.get('emoji', [])) or '—'),
                Stat(t('starboarded'), t('starboarded_value', posts=num(star_posts), count=star_posts)),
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
        busiest = server.get('busiest_day')
        channels = server.get('top_channels', [])
        edition = self._edition(run, gid)

        podium = []
        top_members = server.get('top_members', [])[:3]
        for uid, count in top_members:
            member = guild.get_member(int(uid))
            name = member.display_name if member else await self._display_name(guild, uid)
            podium.append(PodiumEntry(
                name=name,
                count=num(count),
                unit=t('podium_unit', count=count),
                fraction=count / top_members[0][1] if top_members[0][1] else 0,
                avatar=await self._read_asset(member.display_avatar) if member else None,
                initial=name,
                color=self._name_color(member, gid) if member else CREAM,
            ))

        data = ServerCardData(
            **self._card_common(guild, run, server.get('months') or [0] * 12, server['hours'], short_day=True),
            icon=await self._read_asset(guild.icon),
            initial=guild.name,
            name=guild.name,
            mini=[Stat(t('created_in'), str(guild.created_at.year)),
                  Stat(t('members'), num(guild.member_count or server['active_members']))],
            subtitle=t('server_subtitle'),
            hero=num(server['total_messages']),
            hero_after=t('server_hero_after', count=server['total_messages']),
            podium_label=t('podium_label'),
            podium_note=t('podium_note'),
            podium=podium,
            stats=[
                Stat(t('words'), num(server['total_words'])),
                Stat(t('reactions'), num(server['total_reactions'])),
                Stat(t('attachments'), num(server['total_attachments'])),
                Stat(t('busiest_day'), self._date(date.fromisoformat(busiest[0]), gid) if busiest else '—'),
                Stat(t('top_channel'), self._channel_name(guild, channels[0][0]) if channels else '—'),
                Stat(t('top_emoji'), await self._emoji_text(server.get('top_emoji', [])) or '—'),
                Stat(t('starboarded'), t('starboarded_value', posts=num(star_posts), count=star_posts)),
                Stat(t('server_top_starred'), t('top_starred_value', stars=num(top_stars)) if star_posts else '—'),
                Stat(t('quotes_sent'), num(submitted)),
            ],
            year_label=t('server_year_label'),
            day_label=t('server_day_label'),
            top_message=await self._top_message(guild, server.get('top_message'), 'server_most_reacted',
                                                with_author=True),
            footer=(guild.name, t('server_footer', edition=edition)),
            watermark=(guild.name.upper(), edition.upper()),
        )
        return await asyncio.to_thread(render_server_card, data)

    def _name_color(self, member: discord.Member, gid: int) -> tuple[int, int, int]:
        """The member's name colour on the server (their top coloured role), else the card's yellow."""
        color = getattr(member, 'color', None)
        if not self.config.get('roleNameColor', gid) or not color or not color.value:
            return YELLOW
        return readable_name_color(color.to_rgb())

    def _edition(self, run: dict, gid: int) -> str:
        return self.bot.t('wrapped.card.edition', gid, yy=f"{run['year'] % 100:02d}")

    def _card_common(self, guild: discord.Guild, run: dict, months: list[int], hours: list[int],
                     short_day: bool = False) -> dict:
        """Fields both cards share: fonts and the two charts with their notes."""
        gid = guild.id
        t = lambda key, **kw: self.bot.t(f'wrapped.card.{key}', gid, **kw)
        peak_month = _argmax(months)
        peak_hour = _argmax(hours)
        avg = average_hour(hours)
        peak_time = f'{peak_hour:02d}:00'
        day_note = [(t('peak_short' if short_day else 'peak_at', time=peak_time), CREAM)]
        if avg is not None:
            day_note = [(t('average_short' if short_day else 'average_at'), CREAM), (_clock(avg), SKY),
                        (t('peak_sep'), CREAM)] + day_note
        return {
            'fonts': self._fonts(gid),
            'month_labels': [self._month(m, gid)[:1].upper() for m in range(1, 13)],
            'monthly': months,
            'year_note': [(t('hottest_month'), CREAM), (self._month(peak_month + 1, gid).capitalize(), YELLOW)],
            'peak_value': self._num(months[peak_month], gid),
            'peak_unit': t('peak_unit', count=months[peak_month]),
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
        if excerpt:
            text = await _resolve_discord_mentions(excerpt, guild)
        elif message.get('attachments'):
            text = t('attachment_only')
        else:
            text = t('forwarded_only') if message.get('forwarded') else t('attachment_only')
        meta = [self._channel_name(guild, message['channel_id']), self._date(date.fromisoformat(message['date']), gid)]
        if message.get('forwarded'):
            meta.insert(0, t('forwarded'))
        if with_author and message.get('author_id'):
            meta.insert(0, await self._display_name(guild, message['author_id']))
        return TopMessage(
            label=t(label_key),
            text=text,
            meta=' · '.join(meta),
            count=self._num(message['count'], gid),
            count_label=t('reactions_label', count=message['count']),
            emoji=await self._emoji_text([[e, 0] for e in message.get('emoji', [])]),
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

    async def _badge_inputs(self, gid: int, start: datetime, end: datetime) -> tuple[Counter, Counter]:
        """Stars received (starboard) and quotes submitted during the period, by user id."""
        stars = Counter()
        starboard: AsyncCollection = await self.bot.mongo.get_collection(gid, 'starboard')
        async for entry in starboard.find({}):
            try:
                sent = discord.utils.snowflake_time(int(entry['original_message_id']))
            except (KeyError, ValueError, TypeError):
                continue
            if start <= sent < end and entry.get('author_id') is not None:
                stars[str(entry['author_id'])] += entry.get('star_count') or 0

        quotes = Counter()
        quotes_col: AsyncCollection = await self.bot.mongo.get_collection(gid, 'quotes')
        async for entry in quotes_col.find({'timestamp': {'$gte': int(start.timestamp() * 1000),
                                                          '$lt': int(end.timestamp() * 1000)}}):
            if entry.get('submitted_by_id'):
                quotes[str(entry['submitted_by_id'])] += 1
        return stars, quotes

    async def _assign_badges(self, gid: int, docs: list[dict], start: datetime, end: datetime) -> dict[str, int]:
        """Pick every member's badge from the crawl, before it is saved: each doc gets its 'badge' and the
        'badge_metrics' it was picked from. Returns how many members got each badge."""
        stars, quotes = await self._badge_inputs(gid, start, end)
        population = {doc['user_id']: badge_metrics(doc, stars[doc['user_id']], quotes[doc['user_id']])
                      for doc in docs}
        badges = assign_badges(population)
        for doc in docs:
            doc['badge'] = badges[doc['user_id']]
            doc['badge_metrics'] = {k: round(v, 4) for k, v in population[doc['user_id']].items()}
        return dict(Counter(badges.values()))

    async def _badge_population(self, gid: int, year: int, start: datetime, end: datetime) -> dict[str, dict]:
        """Every member's badge metrics from the saved stats (for runs crawled before badges were stored)."""
        stars, quotes = await self._badge_inputs(gid, start, end)
        population = {}
        stats_col: AsyncCollection = await self.bot.mongo.get_collection(gid, 'wrapped_stats')
        async for doc in stats_col.find({'year': year}):
            uid = str(doc['user_id'])
            population[uid] = badge_metrics(doc, stars[uid], quotes[uid])
        return population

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

    def _count(self, noun: str, n: int, gid: int) -> str:
        """'1 message' / '12 messages', with the singular or plural noun for the guild's language."""
        return self.bot.t(f'wrapped.count.{noun}', gid, n=self._num(n, gid), count=n)

    def _server_counts(self, server: dict, gid: int) -> dict:
        return {'messages': self._count('messages', server['total_messages'], gid),
                'members': self._count('members', server['active_members'], gid),
                'channels': self._count('channels', server['channel_count'], gid)}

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

    async def _emoji_text(self, pairs: list) -> str:
        """Up to 3 emoji, space separated ('' when none can be shown)."""
        shown = []
        for value, _count in pairs:
            match = CUSTOM_EMOJI_ID.fullmatch(value)
            if match and not await self._custom_emoji_exists(int(match.group(1))):
                continue
            shown.append(value)
            if len(shown) == 3:
                break
        return ' '.join(shown)

    async def _custom_emoji_exists(self, emoji_id: int) -> bool:
        """Whether a custom emoji's picture can be drawn. The renderer fetches it from Discord's CDN, which
        serves every emoji, from any server; only a deleted one is missing there (and would otherwise be
        drawn as its raw ID). Checked once per emoji."""
        if self.bot.get_emoji(emoji_id) is not None:
            return True
        if emoji_id not in self._emoji_exists:
            try:
                await self.bot.http.get_from_cdn(f'https://cdn.discordapp.com/emojis/{emoji_id}.png')
                self._emoji_exists[emoji_id] = True
            except discord.NotFound:
                self._emoji_exists[emoji_id] = False
            except Exception:
                return False  # network trouble: leave it out this time, try again next card
        return self._emoji_exists[emoji_id]

    @staticmethod
    async def _read_asset(asset: discord.Asset | None) -> bytes | None:
        if asset is None:
            return None
        try:
            # Animated avatars and icons come as a GIF: the renderer picks its best frame, where a PNG
            # would be the first frame, often blank or mid-animation.
            fmt = 'gif' if asset.is_animated() else 'png'
            return await asset.replace(size=256, format=fmt).read()
        except (discord.HTTPException, discord.InvalidArgument, ValueError):
            return None


def setup(bot):
    bot.add_cog(Wrapped(bot))
