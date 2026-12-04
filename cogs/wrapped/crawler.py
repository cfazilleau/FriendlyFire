import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, tzinfo
from typing import Awaitable, Callable

import discord
import emoji

from cogs.quotes.quote_image import DISCORD_EMOJI_REGEX

TOP_N = 5
EXCERPT_CHARS = 300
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
    top_message: dict | None = None  # most reacted message, see WrappedCrawler._summary
    top_messages: list[dict] = field(default_factory=list)  # the TOP_N most reacted, top_message first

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
            'top_message': self.top_message,
            'top_messages': self.top_messages,
            'cards': {},
        }


@dataclass
class CrawlResult:
    users: dict[int, UserAggregate]
    channels: Counter
    days: Counter
    emoji: Counter
    channel_count: int
    top_message: dict | None = None
    top_messages: list[dict] = field(default_factory=list)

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
            'months': [sum(u.months[m] for u in users) for m in range(12)],
            'top_message': self.top_message,
            'top_messages': self.top_messages,
            'active_members': len(self.users),
            'channel_count': self.channel_count,
            'top_members': _top(Counter({uid: u.messages for uid, u in self.users.items()})),
            'top_channels': _top(self.channels),
            'busiest_day': [busiest[0][0], busiest[0][1]] if busiest else None,
            'top_emoji': _top(self.emoji),
        }


# Message flag set on forwarded messages: their content sits in a "snapshot" of the original, which
# py-cord 2.6 does not read (the message itself has no content or attachments).
HAS_SNAPSHOT = 1 << 14


def _keep_top(ranked: list[dict], summary: dict, n: int = TOP_N):
    """Insert a message summary into a most-reacted-first list kept to n entries."""
    ranked.append(summary)
    ranked.sort(key=lambda s: -s['count'])  # stable: on a tie, the message already there stays first
    del ranked[n:]


def _excerpt(content: str | None) -> str:
    return ' '.join((content or '').split())[:EXCERPT_CHARS]


class WrappedCrawler:
    """Reads every readable channel's history over a period and aggregates per-user stats."""

    def __init__(self, guild: discord.Guild, start: datetime, end: datetime, tz: tzinfo,
                 excluded: set[int], progress: ProgressCallback, log: Callable[[str], None],
                 excluded_messages: set[int] = frozenset()):
        self.guild = guild
        self.start = start
        self.end = end
        self.tz = tz
        self.excluded = excluded
        self.excluded_messages = excluded_messages
        self.progress = progress
        self.log = log
        self.users: dict[int, UserAggregate] = {}
        self.channel_totals: Counter = Counter()
        self.day_totals: Counter = Counter()
        self.emoji_totals: Counter = Counter()
        self.top_message: dict | None = None
        self.top_messages: list[dict] = []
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
        perms = channel.permissions_for(self.guild.me)
        return perms.read_messages and perms.read_message_history

    async def collect_channels(self) -> list:
        channels = [c for c in [*self.guild.text_channels, *self.guild.voice_channels] if self._readable(c)]
        threads: dict[int, discord.Thread] = {t.id: t for t in self.guild.threads}

        # Archived threads live under text and forum channels; listed newest-archived first.
        for parent in [*self.guild.text_channels, *self.guild.forum_channels]:
            if not self._readable(parent):
                continue
            # Listing private archived threads needs Manage Threads (and forums have none): asking
            # without it only yields a 403, and failed requests count toward Discord's IP ban limit.
            can_list_private = (isinstance(parent, discord.TextChannel)
                                and parent.permissions_for(self.guild.me).manage_threads)
            for private in (False, True) if can_list_private else (False,):
                try:
                    async for thread in parent.archived_threads(limit=None, private=private):
                        if thread.archive_timestamp and thread.archive_timestamp < self.start:
                            break
                        threads[thread.id] = thread
                except discord.HTTPException as e:
                    self.log(f"Wrapped crawl: could not list archived threads of #{parent.name} ({e})")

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
        await self._resolve_forwards()
        return CrawlResult(self.users, self.channel_totals, self.day_totals, self.emoji_totals, len(channels),
                           self.top_message, self.top_messages)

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
        reactions = sum(r.count for r in message.reactions)
        agg.reactions_received += reactions
        # An excluded message still counts everywhere; it just can never be a highlighted message.
        highlightable = message.id not in self.excluded_messages
        if reactions and highlightable and (len(agg.top_messages) < TOP_N or reactions > agg.top_messages[-1]['count']):
            summary = self._summary(message, channel, local, reactions)
            _keep_top(agg.top_messages, summary)
            agg.top_message = agg.top_messages[0]
            # Not in this member's top 5, it can't be in the server's either: only check when it is.
            if len(self.top_messages) < TOP_N or reactions > self.top_messages[-1]['count']:
                _keep_top(self.top_messages, {**summary, 'author_id': str(author.id)})
                self.top_message = self.top_messages[0]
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

    def _summary(self, message: discord.Message, channel, local: datetime, reactions: int) -> dict:
        """What a card needs to show a message: a short excerpt, where and when, and its reactions."""
        top = sorted(message.reactions, key=lambda r: r.count, reverse=True)[:3]
        summary = {
            'count': reactions,
            'excerpt': _excerpt(message.content),
            'attachments': len(message.attachments),
            'channel_id': str(self._root_id(channel)),
            'date': local.date().isoformat(),
            'url': getattr(message, 'jump_url', None),
            'emoji': [str(r.emoji) for r in top],
        }
        if message.flags.value & HAS_SNAPSHOT:
            # Forwarded: the text is in the snapshot, read once the crawl knows which messages it needs.
            summary['forwarded'] = True
            summary['_source'] = (channel.id, message.id)
        return summary

    async def _resolve_forwards(self):
        """Fill in the text of forwarded top messages from Discord's raw message (one request each, only
        for the few messages that ended up on a card)."""
        summaries = [s for agg in self.users.values() for s in agg.top_messages] + self.top_messages
        fetched: dict[int, dict | None] = {}
        for summary in summaries:
            if not summary or '_source' not in summary:
                continue
            channel_id, message_id = summary.pop('_source')
            if message_id not in fetched:
                try:
                    raw = await self.guild._state.http.get_message(channel_id, message_id)
                    snapshots = raw.get('message_snapshots') or []
                    fetched[message_id] = snapshots[0].get('message') if snapshots else None
                except discord.HTTPException as e:
                    self.log(f"Wrapped crawl: could not read forwarded message {message_id} ({e})")
                    fetched[message_id] = None
            original = fetched[message_id]
            if original:
                summary['excerpt'] = _excerpt(original.get('content'))
                summary['attachments'] = len(original.get('attachments') or [])
