import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta

import discord
from discord.ext import tasks

from database import Database, Forum, Post
from search_verify import BANGKOK, SOURCE_RANK, Competition, SearchError, SearchVerifier, VerificationRetries


log = logging.getLogger(__name__)
RUN_TIMES = tuple(time(hour, tzinfo=BANGKOK) for hour in (8, 14, 20))


@dataclass
class Counts:
    posted: int = 0
    updated: int = 0
    deleted: int = 0
    errors: int = 0
    found: int = 0
    checked: int = 0
    verified: int = 0
    retries: VerificationRetries = field(default_factory=VerificationRetries)

    def summary(self) -> str:
        pending = self.retries.attempted - self.retries.recovered
        return (
            f"พบ {self.found} ลิงก์ · ตรวจแล้ว {self.checked} · ผ่านเกณฑ์ {self.verified} งาน\n"
            f"โพสต์ {self.posted} · อัปเดต {self.updated} · ลบ {self.deleted} · "
            f"ข้อผิดพลาดค้าง {self.errors}\n"
            f"ลองตรวจใหม่หลังหมดเวลา {self.retries.attempted} รายการ · "
            f"สำเร็จ {self.retries.recovered} · ยังตรวจไม่สำเร็จ {pending}"
        )


class Scheduler:
    def __init__(self, bot, db: Database, verifier: SearchVerifier):
        self.bot = bot
        self.db = db
        self.verifier = verifier
        self.lock = asyncio.Lock()

    @tasks.loop(time=RUN_TIMES)
    async def daily(self):
        now = datetime.now(BANGKOK)
        slot = max(
            datetime.combine(day, run_time)
            for day in (now.date() - timedelta(days=1), now.date())
            for run_time in RUN_TIMES
            if datetime.combine(day, run_time) <= now
        )
        report_id = slot.strftime("CR-%Y%m%d-%H%M")
        heading = f"Competition Radar วันที่ {slot:%d/%m/%Y} รอบ {slot:%H:%M} น."
        reference = f"ID การแจ้งเตือน `{report_id}`"
        for forum in self.db.forums():
            try:
                counts = await self.run(forum.guild_id)
                log.info("Daily run %s for guild %s: %s", report_id, forum.guild_id, counts)
                if not counts.errors:
                    status = "สำเร็จ"
                elif counts.checked or counts.posted or counts.updated or counts.deleted:
                    status = "สำเร็จบางส่วน"
                else:
                    status = "ไม่สำเร็จ"
                message = f"**{heading} · {status}**\n{reference}\n{counts.summary()}"
            except Exception:
                log.exception("Daily run %s failed for guild %s", report_id, forum.guild_id)
                message = f"**{heading} · ไม่สำเร็จ**\n{reference}\nรอบนี้หยุดก่อนจบ ดูรายละเอียดใน log ของบอท"
            await self.notify_daily(forum.guild_id, message)

    async def notify_daily(self, guild_id: int, message: str) -> None:
        guild = self.bot.get_guild(guild_id)
        if guild and guild.me:
            update = discord.utils.get(guild.text_channels, name="update")
            channels = (update,) if update else dict.fromkeys((guild.system_channel, *guild.text_channels))
            for channel in channels:
                if channel is None or channel == guild.rules_channel:
                    continue
                permissions = channel.permissions_for(guild.me)
                if not permissions.view_channel or not permissions.send_messages:
                    continue
                try:
                    sent = await channel.send(message)
                    log.info("Daily status for guild %s sent to %s", guild_id, sent.jump_url)
                    return
                except discord.HTTPException as exc:
                    log.warning("Cannot send daily status to channel %s (HTTP %s)", channel.id, exc.status)
        log.warning("No writable text channel for daily status in guild %s", guild_id)

    @daily.before_loop
    async def before_daily(self):
        await self.bot.wait_until_ready()

    async def run(self, guild_id: int | None = None) -> Counts:
        async with self.lock:
            return await self.run_locked(guild_id)

    async def run_locked(self, guild_id: int | None = None) -> Counts:
        counts = Counts()
        selected = [forum for forum in self.db.forums() if guild_id is None or forum.guild_id == guild_id]
        forums = []
        for config in selected:
            try:
                channel = await self.bot.fetch_channel(config.forum_channel_id)
                if isinstance(channel, discord.ForumChannel) and channel.guild.id == config.guild_id:
                    forums.append((config, channel))
                else:
                    counts.errors += 1
            except discord.HTTPException as exc:
                log.warning("Cannot access forum %s (HTTP %s)", config.forum_channel_id, exc.status)
                counts.errors += 1
        if not forums:
            return counts

        now = datetime.now(BANGKOK)
        active = {config.guild_id: self.db.active(config.guild_id) for config, _ in forums}
        events = {post.competition.model_dump_json(): post.competition
                  for posts in active.values() for post in posts}
        refresh_slots = asyncio.Semaphore(5)

        async def refresh(event):
            async with refresh_slots:
                try:
                    return await self.verifier.refresh(event, now, retries=counts.retries)
                except SearchError as exc:
                    counts.errors += 1
                    log.warning("Could not refresh %r: %s", event.name, exc)
                    return None

        refreshed = dict(zip(events, await asyncio.gather(*(refresh(event) for event in events.values()))))
        rechecked = set()
        for config, channel in forums:
            for post in active[config.guild_id]:
                decision = refreshed[post.competition.model_dump_json()]
                if decision:
                    rechecked.add(post.id)
                event = post.competition
                if decision and decision.status == "open":
                    event = use_update(event, decision.competition)
                try:
                    closed = (decision and decision.status == "closed"
                              and SOURCE_RANK[decision.competition.source_tier] <= SOURCE_RANK[event.source_tier])
                    if closed or event.expired(datetime.now(BANGKOK)):
                        await self.bot.delete_post(channel, post)
                        counts.deleted += 1
                    elif post.thread_id:
                        counts.updated += await self.bot.update_post(config, channel, post, event)
                    elif decision and decision.status == "open":
                        counts.posted += await self.bot.publish(config, channel, post, event, recover=True)
                except discord.HTTPException as exc:
                    self.discord_error(config, post, exc, counts)

        try:
            discovery = await self.verifier.discover(datetime.now(BANGKOK), retries=counts.retries)
        except SearchError as exc:
            counts.errors += 1
            log.warning("Could not discover competitions: %s", exc)
            return counts

        counts.found = discovery.found
        counts.checked = discovery.checked
        counts.verified = len(discovery.competitions)
        counts.errors += discovery.errors
        for config, channel in forums:
            for event in discovery.competitions:
                if event.expired(datetime.now(BANGKOK)):
                    continue
                post, created = self.db.reserve(config.guild_id, event)
                if post is None or post.status == "deleted":
                    continue
                try:
                    if post.thread_id:
                        if post.id in rechecked:
                            continue
                        counts.updated += await self.bot.update_post(
                            config, channel, post, use_update(post.competition, event)
                        )
                    else:
                        counts.posted += await self.bot.publish(config, channel, post, event, recover=not created)
                except discord.HTTPException as exc:
                    self.discord_error(config, post, exc, counts)
        return counts

    @staticmethod
    def discord_error(config: Forum, post: Post, exc: discord.HTTPException, counts: Counts) -> None:
        counts.errors += 1
        log.warning("Discord operation for guild %s and post %s failed (HTTP %s)",
                    config.guild_id, post.id, exc.status)


def use_update(previous: Competition, candidate: Competition) -> Competition:
    if SOURCE_RANK[candidate.source_tier] > SOURCE_RANK[previous.source_tier]:
        return previous
    if candidate.deadline_date is None:
        return candidate.model_copy(update={
            "deadline_date": previous.deadline_date, "deadline_at": previous.deadline_at,
        })
    if candidate.deadline_date == previous.deadline_date and candidate.deadline_at is None:
        return candidate.model_copy(update={"deadline_at": previous.deadline_at})
    return candidate
