import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, tzinfo
from typing import Awaitable, Callable

import discord
import emoji

from cogs.quotes.quote_image import DISCORD_EMOJI_REGEX

TOP_N = 5
PROGRESS_INTERVAL = 3.0  # seconds between progress callbacks (avoids edit rate limits)
COUNTED_TYPES = (discord.MessageType.default, discord.MessageType.reply)

ProgressCallback = Callable[[int, int, str, int], Awaitable[None]]


def _top(counter: Counter, n: int = TOP_N) -> list[list]:
    """Mongo-safe top-n list of [key, count] pairs (keys may contain '.' or '$', so no dicts)."""
    return [[str(k), c] for k, c in counter.most_common(n)]


def longest_streak(days: set[date]) -> int:
    best = current = 0
    previous = None
    for d in sorted(days):
        current = current + 1 if previous is not None and d - previous == timedelta(days=1) else 1
        best = max(best, current)
        previous = d
    return best


@dataclass
class UserAggregate:
    messages: int = 0
    words: int = 0
    attachments: int = 0
    reactions_received: int = 0
    emoji_total: int = 0
    channels: Counter = field(default_factory=Counter)
    hours: list[int] = field(default_factory=lambda: [0] * 24)
    weekdays: list[int] = field(default_factory=lambda: [0] * 7)
    months: list[int] = field(default_factory=lambda: [0] * 12)
    days: set[date] = field(default_factory=set)
    replies_to: Counter = field(default_factory=Counter)
    mentions: Counter = field(default_factory=Counter)
    emoji: Counter = field(default_factory=Counter)

    def to_document(self, year: int, user_id: int) -> dict:
        return {
            'year': year,
            'user_id': str(user_id),
            'messages': self.messages,
            'words': self.words,
            'attachments': self.attachments,
            'reactions_received': self.reactions_received,
            'emoji_total': self.emoji_total,
            'channels': _top(self.channels),
            'hours': self.hours,
            'weekdays': self.weekdays,
            'months': self.months,
            'active_days': len(self.days),
            'longest_streak': longest_streak(self.days),
            'replies_to': _top(self.replies_to),
            'mentions': _top(self.mentions),
            'partners': len(set(self.replies_to) | set(self.mentions)),
            'emoji': _top(self.emoji),
            'cards': {},
        }


@dataclass
class CrawlResult:
    users: dict[int, UserAggregate]
    channels: Counter
    days: Counter
    emoji: Counter
    channel_count: int

    def user_documents(self, year: int) -> list[dict]:
        return [agg.to_document(year, uid) for uid, agg in self.users.items()]

    def server_summary(self) -> dict:
        busiest = self.days.most_common(1)
        users = self.users.values()
        return {
            'total_messages': sum(u.messages for u in users),
            'total_words': sum(u.words for u in users),
            'total_attachments': sum(u.attachments for u in users),
            'total_reactions': sum(u.reactions_received for u in users),
            'hours': [sum(u.hours[h] for u in users) for h in range(24)],
            'weekdays': [sum(u.weekdays[d] for u in users) for d in range(7)],
            'active_members': len(self.users),
            'channel_count': self.channel_count,
            'top_members': _top(Counter({uid: u.messages for uid, u in self.users.items()})),
            'top_channels': _top(self.channels),
            'busiest_day': [busiest[0][0], busiest[0][1]] if busiest else None,
            'top_emoji': _top(self.emoji),
        }


class WrappedCrawler:
    """Reads every readable channel's history over a period and aggregates per-user stats."""

    def __init__(self, guild: discord.Guild, start: datetime, end: datetime, tz: tzinfo,
                 excluded: set[int], progress: ProgressCallback, log: Callable[[str], None],
                 only: int | None = None):
        self.guild = guild
        self.only = only  # restrict the crawl to one channel (and its threads), for quick test runs
        self.start = start
        self.end = end
        self.tz = tz
        self.excluded = excluded
        self.progress = progress
        self.log = log
        self.users: dict[int, UserAggregate] = {}
        self.channel_totals: Counter = Counter()
        self.day_totals: Counter = Counter()
        self.emoji_totals: Counter = Counter()
        self.scanned = 0
        self._last_progress = 0.0

    @staticmethod
    def _root_id(channel) -> int:
        # Threads count toward their parent channel so "top channels" stays readable.
        return channel.parent_id if isinstance(channel, discord.Thread) else channel.id

    def _readable(self, channel) -> bool:
        root = self._root_id(channel)
        if channel.id in self.excluded or root in self.excluded:
            return False
        if self.only is not None and root != self.only:
            return False
        perms = channel.permissions_for(self.guild.me)
        return perms.read_messages and perms.read_message_history

    async def collect_channels(self) -> list:
        channels = [c for c in [*self.guild.text_channels, *self.guild.voice_channels] if self._readable(c)]
        threads: dict[int, discord.Thread] = {t.id: t for t in self.guild.threads}

        # Archived threads live under text and forum channels; listed newest-archived first.
        for parent in [*self.guild.text_channels, *self.guild.forum_channels]:
            if not self._readable(parent):
                continue
            for private in (False, True):
                try:
                    async for thread in parent.archived_threads(limit=None, private=private):
                        if thread.archive_timestamp and thread.archive_timestamp < self.start:
                            break
                        threads[thread.id] = thread
                except (discord.Forbidden, discord.HTTPException):
                    pass  # private archived threads need manage_threads; skip silently

        channels += [t for t in threads.values() if self._readable(t)]
        return channels

    async def run(self) -> CrawlResult:
        channels = await self.collect_channels()
        self.log(f"Wrapped crawl: {len(channels)} channels/threads to scan")
        await self._report(0, len(channels), '', force=True)
        for index, channel in enumerate(channels):
            await self._report(index, len(channels), channel.name)
            try:
                async for message in channel.history(limit=None, after=self.start, before=self.end):
                    self._ingest(message, channel)
                    await self._report(index, len(channels), channel.name)
            except (discord.Forbidden, discord.HTTPException) as e:
                self.log(f"Wrapped crawl: skipped #{channel.name} ({e})")
        await self._report(len(channels), len(channels), '', force=True)
        return CrawlResult(self.users, self.channel_totals, self.day_totals, self.emoji_totals, len(channels))

    async def _report(self, done: int, total: int, name: str, force: bool = False):
        now = time.monotonic()
        if not force and now - self._last_progress < PROGRESS_INTERVAL:
            return
        self._last_progress = now
        await self.progress(done, total, name, self.scanned)

    def _ingest(self, message: discord.Message, channel):
        self.scanned += 1
        author = message.author
        if author.bot or message.webhook_id or message.type not in COUNTED_TYPES:
            return

        agg = self.users.setdefault(author.id, UserAggregate())
        local = message.created_at.astimezone(self.tz)
        content = message.content or ''

        channel_id = self._root_id(channel)

        agg.messages += 1
        agg.words += len(content.split())
        agg.attachments += len(message.attachments)
        agg.reactions_received += sum(r.count for r in message.reactions)
        agg.channels[channel_id] += 1
        agg.hours[local.hour] += 1
        agg.weekdays[local.weekday()] += 1
        agg.months[local.month - 1] += 1
        agg.days.add(local.date())

        ref = message.reference.resolved if message.reference else None
        if isinstance(ref, discord.Message) and not ref.author.bot and ref.author.id != author.id:
            agg.replies_to[ref.author.id] += 1
        for user in message.mentions:
            if not user.bot and user.id != author.id:
                agg.mentions[user.id] += 1

        used = DISCORD_EMOJI_REGEX.findall(content) + [e['emoji'] for e in emoji.emoji_list(content)]
        agg.emoji.update(used)
        agg.emoji_total += len(used)

        self.channel_totals[channel_id] += 1
        self.day_totals[local.date().isoformat()] += 1
        self.emoji_totals.update(used)
