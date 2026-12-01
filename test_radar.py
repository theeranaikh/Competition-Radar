import json
import unittest
from datetime import date, datetime, time, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
from pydantic import ValidationError

from bot import RadarBot, deadline_label, near_deadline, thread_title
from database import Database, Forum
from scheduler import Counts, Scheduler
from search_verify import (BANGKOK, CHECK_DEADLINE, Competition, Decision, Discovery, Page, SearchError, SearchVerifier,
                           VerificationRetries, accept, parse_html, pick_discoveries, web_url)

NOW = datetime(2026, 11, 30, 8, tzinfo=BANGKOK)
SOURCE = "https://organizer.example/hackathon"
FORM = "https://apply.example/hackathon"
TITLE = "Bangkok Data Hackathon 2026"
QUOTE = "ปิดรับสมัคร ๓๐ พ.ย. ๒๕๖๙ เวลา 18:00 น. เวลาไทย"
FORM_TEXT = "Applications are open. Submit your team's application"
RECORD = {
    "name": TITLE,
    "category": "Hackathon",
    "summary": "แข่งขันแก้โจทย์ข้อมูลเป็นทีม",
    "organizer": "Bangkok Lab",
    "format": "Onsite กรุงเทพฯ",
    "eligibility": "นักศึกษา",
    "deadline_date": "2026-11-30",
    "deadline_at": "2026-11-30T18:00:00+07:00",
    "source_tier": "Official Site",
    "source_page": 0,
    "registration_page": 1,
    "name_quote": TITLE,
    "region_quote": "Bangkok, Thailand",
    "organizer_quote": "Organized by Bangkok Lab",
    "status_quote": "Applications are open.",
    "registration_quote": "Submit your team's application",
    "deadline_quote": QUOTE,
    "status": "open",
}
PAGES = [
    Page(SOURCE, f"{TITLE} in Bangkok, Thailand. Organized by Bangkok Lab. {QUOTE}", (FORM,)),
    Page(FORM, FORM_TEXT),
]


def event(name=TITLE, days=0):
    return accept(RECORD, PAGES, NOW).competition.model_copy(update={
        "name": name,
        "deadline_date": NOW.date() + timedelta(days=days),
        "deadline_at": None,
        "source_url": SOURCE if name == TITLE else SOURCE + "/" + name.replace(" ", "-"),
        "registration_url": FORM if name == TITLE else FORM + "/" + name.replace(" ", "-"),
    })


class EvidenceTests(unittest.TestCase):
    def test_thai_deadline_uses_explicit_year_on_same_page(self):
        deadline = "4 ธ.ค. 23:59 น. ปิดรับสมัคร"
        edition = "4 ถึง 12 ธ.ค. 2569"
        open_text = "เปิดรับสมัครแล้ว"
        raw = {
            **RECORD,
            "deadline_date": "2026-12-04",
            "deadline_at": "2026-12-04T23:59:00+07:00",
            "deadline_quote": deadline,
            "event_dates": edition,
            "event_quote": edition,
            "status_quote": open_text,
        }
        source = f"{TITLE} in Bangkok, Thailand. Organized by Bangkok Lab. {edition}"
        form = f"{FORM_TEXT} {open_text}"
        pages = [Page(SOURCE, f"{source} {deadline}", (FORM,)), Page(FORM, form)]
        decision = accept(raw, pages, NOW)
        self.assertIsNotNone(decision)
        self.assertEqual(decision.competition.deadline_date, date(2026, 12, 4))
        self.assertIsNone(accept(raw, [Page(SOURCE, source, (FORM,)), Page(FORM, f"{form} {deadline}")], NOW))
        self.assertIsNone(accept({**raw, "deadline_at": "2027-12-04T23:59:00+07:00",
                                  "deadline_date": "2027-12-04"}, pages, NOW))

    def test_empty_main_uses_registration_text_in_body(self):
        page = parse_html(SOURCE, b'<body><main></main><section>Applications are open until 30 November 2026. '
                         b'<a href="https://apply.example/hackathon">Apply now</a></section></body>', "utf-8")
        self.assertIn("Applications are open until 30 November 2026", page.text)
        self.assertEqual(page.links, (FORM,))

    def test_evidence_wins_over_model_urls_and_guesses(self):
        decision = accept({**RECORD, "source_url": "https://guessed.example"}, PAGES, NOW)
        self.assertEqual(decision.competition.source_url, SOURCE)
        self.assertEqual(decision.competition.deadline_date, date(2026, 11, 30))
        self.assertIsNone(accept({**RECORD, "prizes": "50,000 บาท"}, PAGES, NOW))
        self.assertIsNone(accept({**RECORD, "deadline_at": "2026-11-30T19:00:00+07:00"}, PAGES, NOW))
        self.assertIsNone(accept(RECORD, [PAGES[0], Page(FORM + "/other", FORM_TEXT)], NOW))
        self.assertIsNone(accept(RECORD, PAGES, NOW.replace(hour=18)))
        for bad in ("https://10.0.0.1/", "http://[::1]/", "https://user@organizer.example/"):
            with self.assertRaises(ValueError):
                web_url(bad)
        with self.assertRaises(ValidationError):
            Competition.model_validate({**decision.competition.model_dump(), "deadline_date": 123})

    def test_unknown_date_and_conflicting_deadlines(self):
        unknown = accept({**RECORD, "deadline_date": None, "deadline_at": None, "deadline_quote": None},
                         PAGES, NOW)
        self.assertEqual(deadline_label(unknown.competition), CHECK_DEADLINE)
        self.assertFalse(unknown.competition.expired(NOW + timedelta(days=10)))
        closed_form = Page(FORM, FORM_TEXT + " Applications are closed.")
        self.assertIsNone(accept(RECORD, [PAGES[0], closed_form], NOW))
        self.assertEqual(pick_discoveries([Decision(event(days=1), "open"), Decision(event(days=2), "open")]), [])

    def test_boundary_and_title(self):
        with patch("bot.datetime") as clock:
            clock.now.return_value = NOW
            self.assertTrue(near_deadline(event(days=3)))
            self.assertFalse(near_deadline(event(days=4)))
        day = event()
        self.assertFalse(day.expired(NOW.replace(hour=23)))
        self.assertTrue(day.expired(NOW + timedelta(days=1)))
        self.assertLessEqual(len(thread_title(event(name="Thailand " * 30))), 100)


class DatabaseTests(unittest.TestCase):
    def test_history_matches_normalized_url_or_name_within_guild(self):
        db = Database(":memory:")
        self.addCleanup(db.close)
        db.save_forum(Forum(1, 11, {}))
        db.save_forum(Forum(2, 22, {}))
        original, created = db.reserve(1, event())
        self.assertTrue(created)
        db.save_post(original.id, event(days=5), 55, True)
        self.assertEqual(db.active(1)[0].competition.deadline_date, date(2026, 12, 5))
        db.mark_deleted(original.id)
        by_url = event("Renamed").model_copy(update={"source_url": SOURCE + "/?utm_source=mail#details"})
        by_name = event("Unrelated").model_copy(update={"name": " BANGKOK DATA-HACKATHON 2026 "})
        for candidate in (by_url, by_name):
            duplicate, created = db.reserve(1, candidate)
            self.assertFalse(created)
            self.assertEqual(duplicate.status, "deleted")
        self.assertTrue(db.reserve(2, event())[1])


class DiscoveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_ai_verification_retries_one_timeout(self):
        response = AsyncMock()
        response.__aenter__.return_value = response
        response.status = 200
        response.json.return_value = {"choices": [{"message": {"content": json.dumps(RECORD)}}]}
        session = MagicMock()
        session.post.side_effect = [TimeoutError, response, TimeoutError, TimeoutError]
        with patch.dict("os.environ", {"AI_API_KEY": "test", "AI_MODEL": "test", "SERPER_API_KEY": "test"}):
            verifier = SearchVerifier(session)

        retries = VerificationRetries()
        result = await verifier.verify(PAGES, NOW, retries=retries)
        self.assertEqual(result.competition.name, TITLE)
        self.assertEqual(session.post.call_count, 2)
        self.assertEqual(retries, VerificationRetries(attempted=1, recovered=1))

        with self.assertRaisesRegex(SearchError, "TimeoutError"):
            await verifier.verify(PAGES, NOW, retries=retries)
        self.assertEqual(session.post.call_count, 4)
        self.assertEqual(retries, VerificationRetries(attempted=2, recovered=1))

        response.json.return_value = {"choices": [{"message": {"content": "null"}}]}
        session.post.side_effect = [TimeoutError, response]
        self.assertIsNone(await verifier.verify(PAGES, NOW, retries=retries))
        self.assertEqual(retries, VerificationRetries(attempted=3, recovered=2))

    async def test_directory_lead_is_verified_with_its_own_registration_page(self):
        directory = "https://listings.example/hackathons"
        links = [f"https://other{i}.example/contest" for i in range(3)] + [SOURCE]
        html = "".join(f'<a href="{link}">Apply now</a>' for link in links)
        page = parse_html(directory, html.encode(), "utf-8")
        self.assertEqual(page.listings, tuple(links))

        async def bundle(url):
            return [page] if url == directory else PAGES if url == SOURCE else []

        async def verify(pages, now, *, retries):
            return accept(RECORD, pages, now) if pages == PAGES else None

        verifier = object.__new__(SearchVerifier)
        verifier.search = AsyncMock(return_value=[directory])
        verifier.pages_for = AsyncMock(side_effect=bundle)
        verifier.verify = AsyncMock(side_effect=verify)
        discovery = await verifier.discover(NOW)

        self.assertEqual([event.source_url for event in discovery.competitions], [SOURCE])
        self.assertEqual((discovery.found, discovery.checked, discovery.errors), (5, 2, 0))


class SchedulerTests(unittest.IsolatedAsyncioTestCase):
    async def test_daily_notification_prefers_update_channel(self):
        permissions = SimpleNamespace(view_channel=True, send_messages=True)
        system = SimpleNamespace(name="general", send=AsyncMock())
        update = SimpleNamespace(name="update", send=AsyncMock(),
                                 permissions_for=lambda member: permissions)
        guild = SimpleNamespace(me=object(), system_channel=system,
                                text_channels=[system, update], rules_channel=None)
        scheduler = Scheduler(SimpleNamespace(get_guild=lambda guild_id: guild), None, None)

        await scheduler.notify_daily(1, "Daily report")

        update.send.assert_awaited_once_with("Daily report")
        system.send.assert_not_awaited()

    async def test_daily_reports_success_partial_and_failed_in_system_channel(self):
        self.assertEqual(Scheduler.daily.time, [time(hour, tzinfo=BANGKOK) for hour in (8, 14, 20)])
        db = Database(":memory:")
        self.addCleanup(db.close)
        for guild_id in (1, 2, 3, 4):
            db.save_forum(Forum(guild_id, guild_id + 10, {}))
        permissions = SimpleNamespace(view_channel=True, send_messages=True)
        channel = AsyncMock()
        channel.permissions_for = lambda member: permissions
        guild = SimpleNamespace(me=object(), system_channel=channel, text_channels=[], rules_channel=None)
        scheduler = Scheduler(SimpleNamespace(get_guild=lambda guild_id: guild), db, None)
        scheduler.run = AsyncMock(side_effect=[Counts(), Counts(checked=2, errors=1,
                                                                retries=VerificationRetries(2, 1)), Counts(errors=1),
                                               RuntimeError("test failure")])
        with self.assertLogs("scheduler", level="ERROR"), patch("scheduler.datetime", wraps=datetime) as clock:
            clock.now.return_value = NOW.replace(hour=14, minute=3)
            await Scheduler.daily.coro(scheduler)
        reports = [call.args[0] for call in channel.send.await_args_list]
        self.assertEqual(len(reports), 4)
        for report in reports:
            self.assertIn("วันที่ 30/11/2026 รอบ 14:00 น.", report)
            self.assertIn("ID การแจ้งเตือน `CR-20261130-1400`", report)
        self.assertIn("· สำเร็จ**", reports[0])
        self.assertIn("· สำเร็จบางส่วน**", reports[1])
        self.assertIn("ข้อผิดพลาดค้าง 1", reports[1])
        self.assertIn("ลองตรวจใหม่หลังหมดเวลา 2 รายการ · สำเร็จ 1 · ยังตรวจไม่สำเร็จ 1", reports[1])
        self.assertIn("· ไม่สำเร็จ**", reports[2])
        self.assertIn("· ไม่สำเร็จ**", reports[3])

    async def test_setup_permission_error_replies(self):
        db = Database(":memory:")
        self.addCleanup(db.close)
        bot = RadarBot(db, run_now=True)
        self.addAsyncCleanup(bot.close)
        send = AsyncMock()
        interaction = SimpleNamespace(response=SimpleNamespace(send_message=send))
        command = bot.tree.get_command("setup")
        self.assertEqual(command.parameters, [])
        await command._invoke_error_handlers(
            interaction, discord.app_commands.MissingPermissions(["manage_channels"])
        )
        send.assert_awaited_once()
        self.assertTrue(send.await_args.kwargs["ephemeral"])

    async def test_cleanup_and_extension_before_discovery(self):
        db = Database(":memory:")
        self.addCleanup(db.close)
        config = Forum(1, 10, {})
        db.save_forum(config)
        expired = event("Expired", -1)
        closed = event("Closed", 3)
        extended = event(days=-1)
        new = event("New", 7)
        for thread_id, entry in enumerate((expired, closed, extended), start=101):
            post, _ = db.reserve(1, entry)
            db.save_post(post.id, entry, thread_id, False)

        forum = SimpleNamespace(guild=SimpleNamespace(id=1))
        calls = []

        async def delete(_, post):
            calls.append(("delete", post.competition.name))
            db.mark_deleted(post.id)

        async def update(_, __, post, candidate):
            calls.append(("update", candidate.name))
            db.save_post(post.id, candidate, post.thread_id, False)
            return True

        async def publish(_, __, post, candidate, **kwargs):
            calls.append(("publish", candidate.name))
            return True

        async def discover(now, *, retries):
            retries.attempted += 1
            calls.append(("discover", None))
            return Discovery([expired, closed, new], found=5, checked=4, errors=1)

        async def refresh(entry, now, *, retries):
            if entry.name == extended.name:
                retries.attempted += 1
                retries.recovered += 1
            return {
                closed.name: Decision(closed, "closed"),
                extended.name: Decision(event(days=4), "open"),
            }.get(entry.name)

        bot = SimpleNamespace(fetch_channel=AsyncMock(return_value=forum), delete_post=delete,
                              update_post=update, publish=publish)
        verifier = SimpleNamespace(refresh=refresh, discover=discover)
        with patch("scheduler.discord.ForumChannel", SimpleNamespace), patch("scheduler.datetime") as clock:
            clock.now.return_value = NOW
            counts = await Scheduler(bot, db, verifier).run()
        self.assertEqual(calls, [
            ("delete", expired.name), ("delete", closed.name), ("update", extended.name),
            ("discover", None), ("publish", new.name),
        ])
        self.assertEqual((counts.deleted, counts.updated, counts.posted, counts.errors), (2, 1, 1, 1))
        self.assertEqual((counts.found, counts.checked, counts.verified), (5, 4, 3))
        self.assertEqual(counts.retries, VerificationRetries(attempted=2, recovered=1))

    async def test_already_deleted_thread_is_recorded(self):
        db = Database(":memory:")
        self.addCleanup(db.close)
        db.save_forum(Forum(1, 10, {}))
        post, _ = db.reserve(1, event())
        db.save_post(post.id, event(), 99, False)
        bot = RadarBot(db, run_now=True)
        self.addAsyncCleanup(bot.close)
        response = SimpleNamespace(status=404, reason="Not Found")
        thread = SimpleNamespace(delete=AsyncMock(side_effect=discord.NotFound(response, "missing")))
        bot.tracked_thread = AsyncMock(return_value=thread)
        await bot.delete_post(SimpleNamespace(id=10), db.active(1)[0])
        self.assertEqual(db.active(1), [])
        self.assertEqual(db.reserve(1, event())[0].status, "deleted")
