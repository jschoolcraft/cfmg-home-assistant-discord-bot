from contextlib import redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'addons' / 'cfmg_occupancy'))
from meetup_events import (CANCEL, CREATE, MARKER_PREFIX, MAX_DESCRIPTION, MAX_LOCATION, MAX_NAME, SKIP,
                           STATUS_CANCELED, UPDATE, DiscordEvent, Feed, FeedError, MeetupEvent, MeetupEventMap,
                           discord_payload, load_fixture, main, marker_uid, meetup_settings, parse_content_line,
                           parse_feed, plan_sync, unescape_text, unfold)


FIXTURES = Path(__file__).resolve().parent / 'fixtures' / 'meetup'
REAL_FEED = FIXTURES / 'cfmg_feed_2026-12-09.ics'
EDGE_FEED = FIXTURES / 'edge_cases.ics'
DISCORD_FIXTURE = FIXTURES / 'discord_events.json'
CONFIG_YAML = Path(__file__).resolve().parents[1] / 'addons' / 'cfmg_occupancy' / 'config.yaml'
NOW = datetime(2026, 12, 9, 13, 40, tzinfo=timezone.utc)  # Shortly after the feed was captured.
EASTERN = ZoneInfo('America/New_York')
BOT_ID = 900
OPEN_HOUSE = 'event_317519901@meetup.com'
WOODWORKING = 'event_317650384@meetup.com'


def real_feed():
    return parse_feed(REAL_FEED.read_bytes())


def edge_feed():
    return {event.uid: event for event in parse_feed(EDGE_FEED.read_bytes()).events}


def utc(*args):
    return datetime(*args, tzinfo=timezone.utc)


def bot_event(feed, uid, *, event_id=1, creator_id=BOT_ID, **changes):
    """An existing Discord event exactly as the bot would have created it."""
    meetup = next(event for event in feed.events if event.uid == uid)
    payload = discord_payload(meetup, calendar_name=feed.name)
    fields = dict(id=event_id, creator_id=creator_id, name=payload['name'], description=payload['description'],
                  start=payload['scheduled_start_time'], end=payload['scheduled_end_time'],
                  location=payload['location'])
    fields.update(changes)
    return DiscordEvent(**fields)


def by_uid(plan):
    return {item.uid: item for item in plan}


class RealFeedTests(unittest.TestCase):
    def test_captured_feed_parses_every_event_with_eastern_times(self):
        feed = real_feed()
        self.assertEqual(feed.name, 'Cape Fear Makers Guild Meetup Group')
        self.assertEqual(len(feed.events), 10)
        self.assertTrue(all(not event.error and not event.all_day for event in feed.events))
        melco = feed.events[0]
        self.assertEqual(melco.uid, 'event_317653188@meetup.com')
        self.assertEqual(melco.start, datetime(2026, 12, 9, 19, tzinfo=EASTERN))
        self.assertEqual(melco.start.astimezone(timezone.utc), utc(2026, 12, 10, 0))
        self.assertEqual(melco.end - melco.start, timedelta(hours=1))
        self.assertEqual(melco.url, 'https://www.meetup.com/cfmakers/events/317653188/')
        self.assertIn('set it up, use it, create custom', melco.description)

    def test_feed_quirks_trailing_spaces_unicode_and_markdown_escapes(self):
        events = {event.uid: event for event in real_feed().events}
        self.assertEqual(events['event_316027438@meetup.com'].name, 'Using the Fiber Laser')
        self.assertIn('“cigar” style', events['event_317525491@meetup.com'].description)
        self.assertIn(r'**\*\*Preregistration is required.\*\***', events['event_317525491@meetup.com'].description)
        self.assertTrue(all(event.location == '' for event in events.values()))

    def test_payload_strips_group_name_and_falls_back_to_the_meetup_url_for_location(self):
        feed = real_feed()
        payload = discord_payload(feed.events[0], calendar_name=feed.name)
        self.assertTrue(payload['description'].startswith('**Free for Members'))
        self.assertTrue(payload['description'].endswith(MARKER_PREFIX + 'event_317653188@meetup.com'))
        self.assertIn('https://www.meetup.com/cfmakers/events/317653188/', payload['description'])
        self.assertEqual(payload['location'], 'https://www.meetup.com/cfmakers/events/317653188/')
        self.assertEqual(payload['entity_type'], 3)
        configured = discord_payload(feed.events[0], calendar_name=feed.name, default_location='123 Main St')
        self.assertEqual(configured['location'], '123 Main St')

    def test_empty_discord_creates_every_future_event(self):
        plan = plan_sync(real_feed(), [], bot_user_id=BOT_ID, now=NOW)
        self.assertEqual([item.action for item in plan], [CREATE] * 10)
        self.assertEqual(plan[0].payload['scheduled_start_time'], utc(2026, 12, 10, 0))


class ParsingTests(unittest.TestCase):
    def test_unfolding_rejoins_utf8_split_across_a_fold(self):
        events = edge_feed()
        folded = events['folded@example.test']
        self.assertEqual(folded.name, 'Folded and escaped, event')
        self.assertEqual(folded.description,
                         'Edge Group\nLine one, with comma; semicolon\nBackslash \\ kept\nCafé “quoted” end')
        self.assertEqual(folded.url, 'https://example.test/folded')
        self.assertEqual(unfold(b'A:1\r\n\tb\nB:2\r\n'), ['A:1b', 'B:2'])

    def test_unescape_and_quoted_parameters(self):
        self.assertEqual(unescape_text(r'a\,b\;c\\n\nd\Ne'), 'a,b;c\\n\nd\ne')
        self.assertEqual(parse_content_line('DTSTART;TZID="Zone:With;Colon":20270101T000000'),
                         ('DTSTART', {'TZID': 'Zone:With;Colon'}, '20270101T000000'))
        self.assertEqual(edge_feed()['utc@example.test'].location, 'Makerspace, 123 Main St; Back door')

    def test_utc_tzid_and_dst_transitions(self):
        events = edge_feed()
        self.assertEqual(events['utc@example.test'].start, utc(2027, 1, 15, 23))
        self.assertEqual(events['spring@example.test'].start.astimezone(timezone.utc), utc(2027, 3, 14, 23))
        self.assertEqual(events['fall@example.test'].start.astimezone(timezone.utc), utc(2027, 11, 8, 0))
        # 02:30 does not exist on spring-forward day; zoneinfo uses the pre-transition offset.
        gap = events['gap@example.test']
        self.assertEqual(gap.start.astimezone(timezone.utc), utc(2027, 3, 14, 7, 30))
        self.assertEqual(gap.end - gap.start, timedelta(hours=1, minutes=30))
        windows = events['windows@example.test']
        self.assertEqual(windows.start.astimezone(timezone.utc), utc(2027, 7, 1, 16))

    def test_all_day_events_span_local_midnights(self):
        event = edge_feed()['allday@example.test']
        self.assertTrue(event.all_day)
        self.assertEqual(event.start, datetime(2027, 3, 20, tzinfo=EASTERN))
        self.assertEqual(event.end, datetime(2027, 3, 22, tzinfo=EASTERN))

    def test_unreadable_entries_are_reported_not_raised(self):
        self.assertIn('unknown time zone', edge_feed()['badzone@example.test'].error)
        plan = by_uid(plan_sync(parse_feed(EDGE_FEED.read_bytes()), [], bot_user_id=BOT_ID, now=NOW))
        self.assertEqual(plan['badzone@example.test'].action, SKIP)
        self.assertIn('unknown time zone', plan['badzone@example.test'].reason)
        with self.assertRaises(FeedError):
            parse_feed(b'<html>Not a calendar</html>')


class PlanTests(unittest.TestCase):
    def test_unchanged_event_is_skipped_as_up_to_date(self):
        feed = real_feed()
        plan = by_uid(plan_sync(feed, [bot_event(feed, OPEN_HOUSE)], bot_user_id=BOT_ID, now=NOW))
        self.assertEqual(plan[OPEN_HOUSE].action, SKIP)
        self.assertEqual(plan[OPEN_HOUSE].reason, 'up to date')
        self.assertEqual(sum(item.action == CREATE for item in plan.values()), 9)

    def test_rescheduled_event_becomes_an_update_with_field_diffs(self):
        feed = real_feed()
        old = bot_event(feed, OPEN_HOUSE)
        moved = replace(old, start=old.start - timedelta(hours=1), end=old.end - timedelta(hours=1))
        item = by_uid(plan_sync(feed, [moved], bot_user_id=BOT_ID, now=NOW))[OPEN_HOUSE]
        self.assertEqual(item.action, UPDATE)
        self.assertEqual(item.discord_event_id, old.id)
        self.assertEqual([change[0] for change in item.changes], ['scheduled_start_time', 'scheduled_end_time'])
        self.assertEqual(item.changes[0][1:], (utc(2026, 12, 10, 22, 30), utc(2026, 12, 10, 23, 30)))

    def test_event_removed_from_feed_is_cancelled_only_if_future_and_bot_owned(self):
        feed = real_feed()
        existing = [
            DiscordEvent(1, BOT_ID, 'Gone', f'x\n{MARKER_PREFIX}gone@meetup.com', utc(2026, 12, 20), utc(2026, 12, 20, 1), ''),
            DiscordEvent(2, BOT_ID, 'Gone past', f'{MARKER_PREFIX}old@meetup.com', utc(2026, 12, 1), utc(2026, 12, 1, 1), ''),
            DiscordEvent(3, 555, 'Human', f'{MARKER_PREFIX}human@meetup.com', utc(2026, 12, 20), utc(2026, 12, 20, 1), ''),
            DiscordEvent(4, 555, 'Board meeting', 'no marker', utc(2026, 12, 20), utc(2026, 12, 20, 1), ''),
            DiscordEvent(5, BOT_ID, 'Bot, not Meetup', 'no marker', utc(2026, 12, 20), utc(2026, 12, 20, 1), ''),
        ]
        plan = plan_sync(feed, existing, bot_user_id=BOT_ID, now=NOW)
        touched = {item.discord_event_id: item for item in plan if item.action in (UPDATE, CANCEL)}
        self.assertEqual(list(touched), [1])
        self.assertEqual(touched[1].reason, 'no longer in the Meetup feed')
        skipped = {item.discord_event_id: item.reason for item in plan if item.action == SKIP}
        self.assertIn('already started or past', skipped[2])
        self.assertIn('not created by the bot', skipped[3])
        self.assertNotIn(4, skipped)
        self.assertNotIn(5, skipped)

    def test_empty_feed_never_cancels(self):
        existing = DiscordEvent(1, BOT_ID, 'Keep', f'{MARKER_PREFIX}keep@meetup.com', utc(2026, 12, 20),
                                utc(2026, 12, 20, 1), '')
        plan = plan_sync(Feed(), [existing], bot_user_id=BOT_ID, now=NOW)
        self.assertEqual([(item.action, item.reason) for item in plan],
                         [(SKIP, 'feed has no readable events; refusing to cancel')])

    def test_non_bot_copy_of_a_feed_event_is_untouched_and_the_bot_creates_its_own(self):
        feed = real_feed()
        copy = bot_event(feed, WOODWORKING, event_id=7, creator_id=555, name='Different name')
        plan = plan_sync(feed, [copy], bot_user_id=BOT_ID, now=NOW)
        self.assertEqual([i.action for i in plan if i.discord_event_id == 7], [SKIP])
        self.assertEqual(by_uid([i for i in plan if i.action == CREATE])[WOODWORKING].discord_event_id, None)

    def test_past_and_in_progress_feed_events_are_skipped(self):
        feed = real_feed()
        during = utc(2026, 12, 10, 0, 30)  # The Melco session runs 00:00-01:00 UTC.
        plan = by_uid(plan_sync(feed, [], bot_user_id=BOT_ID, now=during))
        self.assertEqual(plan['event_317653188@meetup.com'].action, SKIP)
        self.assertIn('already started', plan['event_317653188@meetup.com'].reason)
        later = by_uid(plan_sync(feed, [], bot_user_id=BOT_ID, now=utc(2026, 12, 15, 0)))
        self.assertEqual(later['event_317653188@meetup.com'].reason, 'past event')
        self.assertEqual(later[OPEN_HOUSE].reason, 'past event')
        edges = by_uid(plan_sync(parse_feed(EDGE_FEED.read_bytes()), [], bot_user_id=BOT_ID, now=NOW))
        self.assertEqual(edges['past@example.test'].reason, 'past event')

    def test_cancelled_on_meetup_cancels_the_bot_event(self):
        feed = parse_feed(EDGE_FEED.read_bytes())
        existing = DiscordEvent(9, BOT_ID, 'Called off', f'{MARKER_PREFIX}cancelled@example.test',
                                utc(2027, 2, 1), utc(2027, 2, 1, 1), '')
        self.assertEqual(by_uid(plan_sync(feed, [existing], bot_user_id=BOT_ID, now=NOW))['cancelled@example.test'].action,
                         CANCEL)
        self.assertEqual(by_uid(plan_sync(feed, [], bot_user_id=BOT_ID, now=NOW))['cancelled@example.test'].action, SKIP)

    def test_sqlite_map_identifies_events_whose_marker_was_edited_out(self):
        feed = real_feed()
        edited = bot_event(feed, OPEN_HOUSE, event_id=42, description='A moderator rewrote this.')
        plan = by_uid(plan_sync(feed, [edited], bot_user_id=BOT_ID, now=NOW, uid_map={42: OPEN_HOUSE}))
        self.assertEqual(plan[OPEN_HOUSE].action, UPDATE)
        self.assertEqual([change[0] for change in plan[OPEN_HOUSE].changes], ['description'])
        without_map = plan_sync(feed, [edited], bot_user_id=BOT_ID, now=NOW)
        self.assertEqual(by_uid(without_map)[OPEN_HOUSE].action, CREATE)

    def test_duplicate_bot_events_keep_the_oldest_and_cancel_the_rest(self):
        feed = real_feed()
        plan = plan_sync(feed, [bot_event(feed, OPEN_HOUSE, event_id=10), bot_event(feed, OPEN_HOUSE, event_id=11)],
                         bot_user_id=BOT_ID, now=NOW)
        cancels = [item for item in plan if item.action == CANCEL]
        self.assertEqual([(item.discord_event_id, item.reason) for item in cancels], [(11, 'duplicate of Discord event 10')])

    def test_event_cancelled_by_a_moderator_in_discord_is_not_recreated(self):
        feed = real_feed()
        cancelled = bot_event(feed, OPEN_HOUSE, status=STATUS_CANCELED)
        item = by_uid(plan_sync(feed, [cancelled], bot_user_id=BOT_ID, now=NOW))[OPEN_HOUSE]
        self.assertEqual(item.action, SKIP)

    def test_discord_limits_keep_the_marker(self):
        event = MeetupEvent('long@example.test', 'N' * 150, 'D' * 3000, utc(2027, 1, 1), utc(2027, 1, 1, 1),
                            location='L' * 150, url='https://example.test/long')
        payload = discord_payload(event)
        self.assertEqual(len(payload['name']), MAX_NAME)
        self.assertEqual(len(payload['location']), MAX_LOCATION)
        self.assertLessEqual(len(payload['description']), MAX_DESCRIPTION)
        self.assertEqual(marker_uid(payload['description']), 'long@example.test')
        self.assertIn('…\n\nhttps://example.test/long\n\n', payload['description'])

    def test_recurring_rules_are_not_expanded(self):
        event = MeetupEvent('r@example.test', 'Weekly', '', utc(2027, 1, 1), utc(2027, 1, 1, 1), recurring=True)
        self.assertEqual(plan_sync(Feed(events=[event]), [], bot_user_id=BOT_ID, now=NOW)[0].action, SKIP)


class StorageAndSettingsTests(unittest.TestCase):
    def test_uid_map_round_trip_is_scoped_by_guild(self):
        with TemporaryDirectory() as folder:
            store = MeetupEventMap(Path(folder) / 'meetup_events.sqlite3')
            store.initialize()
            store.initialize()
            store.record(1, OPEN_HOUSE, 100)
            store.record(1, OPEN_HOUSE, 101)
            store.record(2, OPEN_HOUSE, 200)
            self.assertEqual(store.by_discord_id(1), {101: OPEN_HOUSE})
            store.forget(1, 101)
            self.assertEqual(store.by_discord_id(1), {})
            self.assertEqual(store.by_discord_id(2), {200: OPEN_HOUSE})

    def test_settings_defaults_and_validation(self):
        settings = meetup_settings({})
        self.assertFalse(settings.enabled)
        self.assertIn('cape-fear-makers-guild', settings.ical_url)
        self.assertIsNone(settings.announce_channel_id)
        self.assertEqual(settings.interval_minutes, 60)
        self.assertEqual(settings.default_location, 'Cape Fear Makers Guild, 808 S 17th Street, Wilmington, NC')
        self.assertEqual(meetup_settings({'meetup_default_location': ''}).default_location, '')
        configured = meetup_settings({'meetup_sync_enabled': True, 'meetup_announce_channel_id': '123',
                                      'meetup_sync_interval_minutes': 30})
        self.assertEqual((configured.enabled, configured.announce_channel_id, configured.interval_minutes),
                         (True, 123, 30))
        for bad in ({'meetup_ical_url': 'http://insecure.example/ical'}, {'meetup_announce_channel_id': 'abc'},
                    {'meetup_sync_interval_minutes': 5}, {'meetup_sync_interval_minutes': '60'}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                meetup_settings(bad)

    def test_app_options_declare_the_meetup_settings_disabled_by_default(self):
        text = CONFIG_YAML.read_text(encoding='utf-8')
        for line in ('meetup_sync_enabled: false', 'meetup_ical_url: str?', 'meetup_sync_enabled: bool',
                     'meetup_announce_channel_id: str?', 'meetup_sync_interval_minutes: int(15,1440)'):
            self.assertIn(line, text)


class DryRunTests(unittest.TestCase):
    def run_cli(self, *args):
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(main(['--dry-run', '--ics', str(REAL_FEED), '--now', NOW.isoformat(), *args]), 0)
        return output.getvalue()

    def test_dry_run_with_no_existing_events(self):
        output = self.run_cli()
        self.assertIn('DRY RUN', output)
        self.assertIn('CREATE  Using the Melco Embroidery Machine', output)
        self.assertIn('Wed Dec 9 2026 7:00 PM – 8:00 PM EST', output)
        self.assertTrue(output.endswith('Summary: 10 create, 0 update, 0 cancel, 0 skip\n'))

    def test_dry_run_with_fixture_shows_update_cancel_and_skip(self):
        output = self.run_cli('--existing', str(DISCORD_FIXTURE))
        self.assertIn('UPDATE  Open House', output)
        self.assertIn('scheduled_start_time: 2026-12-10 5:30 PM EST → 2026-12-10 6:30 PM EST', output)
        self.assertIn('CANCEL  Laser Cutter Basics', output)
        self.assertIn('no longer in the Meetup feed', output)
        self.assertIn("SKIP    Last Week's Class", output)
        self.assertIn('SKIP    Member-run Woodworking Copy', output)
        self.assertNotIn('Board Meeting', output)
        self.assertIn('Summary: 9 create, 1 update, 1 cancel, 2 skip', output)

    def test_fixture_loader_and_options_file(self):
        bot_user_id, events = load_fixture(DISCORD_FIXTURE)
        self.assertEqual((bot_user_id, len(events), events[0].start), (BOT_ID, 5, utc(2026, 12, 10, 22, 30)))
        with TemporaryDirectory() as folder:
            options = Path(folder) / 'options.json'
            options.write_text(json.dumps({'meetup_sync_enabled': False, 'meetup_announce_channel_id': '77',
                                           'meetup_sync_interval_minutes': 120}), encoding='utf-8')
            output = self.run_cli('--options', str(options))
        self.assertIn('enabled=false, every 120 min, announce channel: 77', output)


if __name__ == '__main__':
    unittest.main()
