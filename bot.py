import argparse
import asyncio
import logging
import os
from dataclasses import replace
from datetime import datetime

import aiohttp
import discord
from discord import app_commands
from dotenv import load_dotenv

from database import Database, Forum, Post
from scheduler import Scheduler
from search_verify import BANGKOK, CATEGORIES, CHECK_DEADLINE, Competition, PublicResolver, SearchVerifier

log = logging.getLogger(__name__)
OPEN = "Open"
NEAR = "ใกล้ปิดรับสมัคร"
TAGS = (*CATEGORIES, OPEN, NEAR)
FORUM_TOPIC = "ข่าวการแข่งขันเทคโนโลยี | Competition Radar"


def near_deadline(event: Competition) -> bool:
    return event.deadline_date is not None and 0 <= (event.deadline_date - datetime.now(BANGKOK).date()).days <= 3


def deadline_label(event: Competition) -> str:
    if event.deadline_at:
        return event.deadline_at.astimezone(BANGKOK).strftime("%d/%m/%Y %H:%M น. (เวลาไทย)")
    if event.deadline_date:
        return f"{event.deadline_date:%d/%m/%Y} {CHECK_DEADLINE}"
    return CHECK_DEADLINE


def thread_title(event: Competition) -> str:
    head = f"[{event.category}] "
    tail = f" (ปิดรับสมัคร {event.deadline_date:%d/%m/%Y})" if event.deadline_date else ""
    room = 100 - len(head) - len(tail)
    name = event.name if len(event.name) <= room else event.name[:room - 1].rstrip() + "…"
    return head + name + tail


def thread_embed(post_id: int, event: Competition) -> discord.Embed:
    safe = discord.utils.escape_markdown
    embed = discord.Embed(title=event.name, description=safe(event.summary), colour=0x317D78)
    embed.add_field(name="ผู้จัด / รูปแบบ", value=f"{safe(event.organizer)}\n{safe(event.format)}", inline=False)
    embed.add_field(name="คุณสมบัติผู้สมัคร", value=safe(event.eligibility), inline=False)
    start = event.opens_date.strftime("%d/%m/%Y") if event.opens_date else "ไม่ระบุวันเปิดรับสมัคร"
    embed.add_field(name="ช่วงรับสมัคร", value=f"{start} ถึง {deadline_label(event)}", inline=False)
    embed.add_field(name="วันแข่งขัน", value=safe(event.event_dates or "ไม่ระบุ"))
    embed.add_field(name="รางวัล / สิทธิประโยชน์", value=safe(event.prizes or "ไม่ระบุ"), inline=False)
    embed.add_field(name="แหล่งอ้างอิง",
                    value=f"หน้าประกาศ · {event.source_tier}\n<{event.source_url}>", inline=False)
    embed.add_field(name="หน้าสมัคร", value=f"<{event.registration_url}>", inline=False)
    embed.set_footer(text=f"Competition Radar #{post_id}")
    return embed


def applied_tags(config: Forum, channel: discord.ForumChannel, event: Competition, near: bool):
    tags = {tag.id: tag for tag in channel.available_tags}
    by_name = {tag.name: tag for tag in tags.values()}
    selected = [tags.get(config.tag_ids.get(name)) or by_name.get(name)
                for name in (event.category, NEAR if near else OPEN)]
    return [tag for tag in selected if tag]


class RadarBot(discord.Client):
    def __init__(self, db: Database, *, run_now: bool):
        super().__init__(intents=discord.Intents(guilds=True), allowed_mentions=discord.AllowedMentions.none())
        self.db = db
        self.run_now = run_now
        self.tree = app_commands.CommandTree(self)
        setup = app_commands.Command(name="setup", description="ตั้งค่าห้องข่าวการแข่งขัน",
                                     callback=self.setup_command)
        setup.error(type(self).setup_error)
        self.tree.add_command(setup)
        self.session: aiohttp.ClientSession | None = None
        self.scheduler: Scheduler | None = None
        self.once: asyncio.Task | None = None
        self.one_shot_error: Exception | None = None

    async def setup_hook(self):
        self.session = aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(resolver=PublicResolver()),
            timeout=aiohttp.ClientTimeout(total=15),
            headers={"User-Agent": "CompetitionRadar/1.0"},
        )
        self.scheduler = Scheduler(self, self.db, SearchVerifier(self.session))
        if self.run_now:
            self.once = asyncio.create_task(self.run_once())
        else:
            await self.tree.sync()
            self.scheduler.daily.start()

    async def close(self):
        if self.scheduler and self.scheduler.daily.is_running():
            daily_task = self.scheduler.daily.get_task()
            self.scheduler.daily.cancel()
            if daily_task:
                await asyncio.gather(daily_task, return_exceptions=True)
        if self.once and self.once is not asyncio.current_task() and not self.once.done():
            self.once.cancel()
            await asyncio.gather(self.once, return_exceptions=True)
        if self.session:
            await self.session.close()
        await super().close()

    async def run_once(self):
        try:
            await self.wait_until_ready()
            if not self.db.forums():
                raise RuntimeError("ต้องใช้ /setup ในเซิร์ฟเวอร์ก่อนรัน --run-now")
            counts = await self.scheduler.run()
            log.info("Manual run: %s", counts)
            if counts.errors:
                raise RuntimeError("รอบทดสอบเสร็จพร้อมข้อผิดพลาด ดูรายละเอียดใน log")
        except Exception as exc:
            self.one_shot_error = exc
        finally:
            await self.close()

    @app_commands.guild_only()
    @app_commands.default_permissions(manage_channels=True)
    @app_commands.checks.has_permissions(manage_channels=True)
    @app_commands.describe(name="ชื่อห้อง Forum", category="หมวดหมู่ Discord สำหรับห้อง Forum")
    async def setup_command(
        self, interaction: discord.Interaction, name: app_commands.Range[str, 1, 100] = "tech-ai-competitions",
        category: discord.CategoryChannel | None = None,
    ):
        await interaction.response.defer(ephemeral=True, thinking=True)
        await interaction.edit_original_response(content="กำลังเตรียมห้อง Forum และค้นหาการแข่งขันรอบแรก…")
        guild = interaction.guild
        try:
            async with self.scheduler.lock:
                config = next((forum for forum in self.db.forums() if forum.guild_id == guild.id), None)
                channel = None
                if config:
                    try:
                        channel = await self.fetch_channel(config.forum_channel_id)
                    except discord.NotFound:
                        pass
                if channel is None:
                    channel = next((candidate for candidate in await guild.fetch_channels()
                                    if isinstance(candidate, discord.ForumChannel)
                                    and candidate.topic == FORUM_TOPIC), None)
                if channel is None:
                    if "COMMUNITY" not in guild.features:
                        await interaction.edit_original_response(content="เปิด Community ใน Server Settings ก่อนสร้างห้อง Forum")
                        return
                    channel = await guild.create_forum(
                        name.strip() or "tech-ai-competitions", category=category, topic=FORUM_TOPIC,
                        available_tags=[discord.ForumTag(name=tag) for tag in TAGS],
                        reason="Competition Radar /setup",
                    )
                config = Forum(guild.id, channel.id, {tag.name: tag.id for tag in channel.available_tags})
                self.db.save_forum(config)
                counts = await self.scheduler.run_locked(guild.id)
            await interaction.edit_original_response(content=(
                f"{channel.mention}\nพบ {counts.found} ลิงก์ · ตรวจแล้ว {counts.checked} · "
                f"ผ่านเกณฑ์ {counts.verified} งาน\n"
                f"โพสต์ {counts.posted} · อัปเดต {counts.updated} · ลบ {counts.deleted} · "
                f"ข้อผิดพลาด {counts.errors}"
            ))
        except discord.Forbidden:
            await interaction.edit_original_response(content="บอทไม่มีสิทธิ์สร้างหรือจัดการห้อง Forum ในหมวดหมู่นี้")
        except Exception:
            log.exception("Setup failed for guild %s", guild.id)
            if not interaction.is_expired():
                await interaction.edit_original_response(content="ตั้งค่าหรือค้นหารอบแรกไม่สำเร็จ ให้ตรวจ log ของบอท")

    async def setup_error(self, interaction: discord.Interaction, error: app_commands.AppCommandError):
        if isinstance(error, app_commands.MissingPermissions):
            await interaction.response.send_message("คำสั่งนี้ต้องใช้สิทธิ์ Manage Channels หรือ Administrator",
                                                    ephemeral=True)
            return
        log.error("Setup command error", exc_info=error)
        if not interaction.response.is_done():
            await interaction.response.send_message("เรียกใช้ /setup ไม่สำเร็จ ให้ตรวจ log ของบอท", ephemeral=True)

    async def tracked_thread(self, channel: discord.ForumChannel, thread_id: int) -> discord.Thread | None:
        try:
            thread = await self.fetch_channel(thread_id)
        except discord.NotFound:
            return None
        if isinstance(thread, discord.Thread) and thread.parent_id == channel.id:
            return thread
        return None

    async def recovered_thread(self, channel: discord.ForumChannel, post: Post) -> discord.Thread | None:
        async def matches(thread):
            if thread.parent_id != channel.id or thread.owner_id != self.user.id:
                return False
            try:
                message = await thread.fetch_message(thread.id)
            except discord.NotFound:
                return False
            marker = f"Competition Radar #{post.id}"
            return any(embed.footer.text == marker for embed in message.embeds)

        for thread in await channel.guild.active_threads():
            if await matches(thread):
                return thread
        async for thread in channel.archived_threads(limit=None):
            if await matches(thread):
                return thread
        return None

    async def publish(self, config: Forum, channel: discord.ForumChannel, post: Post,
                      event: Competition, *, recover: bool) -> bool:
        thread = await self.recovered_thread(channel, post) if recover else None
        near = near_deadline(event)
        if thread is None:
            if event.expired(datetime.now(BANGKOK)):
                return False
            created = await channel.create_thread(
                name=thread_title(event), embed=thread_embed(post.id, event),
                applied_tags=applied_tags(config, channel, event, near),
            )
            thread = created.thread
            self.db.save_post(post.id, event, thread.id, near)
        else:
            self.db.save_post(post.id, post.competition, thread.id, post.near_deadline)
            await self.update_post(config, channel, replace(post, thread_id=thread.id), event)
        return True

    async def delete_post(self, channel: discord.ForumChannel, post: Post):
        thread = (await self.tracked_thread(channel, post.thread_id) if post.thread_id
                  else await self.recovered_thread(channel, post))
        if thread:
            try:
                await thread.delete(reason="Competition Radar: registration closed")
            except discord.NotFound:
                pass
        self.db.mark_deleted(post.id)

    async def update_post(self, config: Forum, channel: discord.ForumChannel,
                          post: Post, event: Competition) -> bool:
        thread = await self.tracked_thread(channel, post.thread_id)
        if thread is None:
            self.db.mark_deleted(post.id)
            return False
        near = near_deadline(event)
        deadline_changed = (event.deadline_date, event.deadline_at) != (
            post.competition.deadline_date, post.competition.deadline_at
        )
        notices = []
        if deadline_changed:
            notices.append(f"อัปเดตกำหนดปิดรับสมัคร {deadline_label(event)}")
        if near and (not post.near_deadline or deadline_changed):
            notices.append("ใกล้ปิดรับสมัครแล้ว")
        desired = applied_tags(config, channel, event, near)
        managed = set(config.tag_ids.values()) | {tag.id for tag in channel.available_tags if tag.name in TAGS}
        other = [tag for tag in thread.applied_tags if tag.id not in managed]
        desired += other[:5 - len(desired)]
        desired_name = thread_title(event)
        tags_changed = {tag.id for tag in desired} != {tag.id for tag in thread.applied_tags}
        changed = event != post.competition
        if changed or notices or tags_changed or thread.name != desired_name:
            edits = {}
            if thread.archived:
                edits["archived"] = False
            if tags_changed:
                edits["applied_tags"] = desired
            if thread.name != desired_name:
                edits["name"] = desired_name
            if edits:
                thread = await thread.edit(**edits)
            if changed:
                try:
                    starter = await thread.fetch_message(thread.id)
                    await starter.edit(embed=thread_embed(post.id, event))
                except discord.NotFound:
                    log.warning("Starter message missing for thread %s", thread.id)
            if notices:
                message = "\n".join(notices)
                recent = [m async for m in thread.history(limit=5)]
                if not any(m.author.id == self.user.id and m.content == message for m in recent):
                    await thread.send(message)
            self.db.save_post(post.id, event, thread.id, near)
            return True
        return False


async def main(run_now: bool):
    load_dotenv()
    required = ["DISCORD_TOKEN", "AI_API_KEY", "AI_MODEL"]
    missing = [key for key in required if not os.getenv(key)]
    if missing:
        raise SystemExit("Missing environment variables: " + ", ".join(missing))
    if not (os.getenv("SERPER_API_KEY") or os.getenv("BRAVE_SEARCH_API_KEY")):
        raise SystemExit("Set SERPER_API_KEY or BRAVE_SEARCH_API_KEY")
    db = Database(os.getenv("DATABASE_PATH", "radar.sqlite3"))
    try:
        async with RadarBot(db, run_now=run_now) as bot:
            await bot.start(os.environ["DISCORD_TOKEN"])
            if bot.one_shot_error:
                raise bot.one_shot_error
    finally:
        db.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Discord Competition Radar")
    parser.add_argument("--run-now", action="store_true", help="run once for configured forums, then exit")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    asyncio.run(main(parser.parse_args().run_now))
