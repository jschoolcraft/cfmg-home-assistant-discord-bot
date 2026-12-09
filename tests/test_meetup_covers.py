import asyncio
import base64
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import timedelta
import io
import json
import re
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'addons' / 'cfmg_occupancy'))
import meetup_events
from meetup_events import (CREATE, MATCHED, MAX_IMAGE_BYTES, REVIEW, SKIP, UPDATE, DiscordEvent, Feed,
                           MeetupEventMap, VenueError, VenueLookup, best_image, cover_fields, cover_image_url,
                           fetch_cover_image, image_data_uri, image_from_page, load_cover, main, meetup_settings,
                           plan_cover, plan_sync)
from test_meetup_events import BOT_ID, CONFIG_YAML, NOW, REAL_FEED, bot_event, by_uid, real_feed
from test_meetup_venues import MELCO, PAGES, FakeFetch, apply, ld, page, url_of


DOCS = Path(__file__).resolve().parents[1] / 'docs' / 'meetup-sync.md'
IMAGES = 'https://secure-content.meetupstatic.com/images/classic-events/537377608/'
MELCO_COVER = IMAGES + '676x676.jpg'
JPEG = b'\xff\xd8\xff\xe0' + b'\x00' * 100
PNG = b'\x89PNG\r\n\x1a\n' + b'\x00' * 100
WEBP = b'RIFF\x00\x00\x00\x00WEBPVP8 ' + b'\x00' * 100


def with_image(feed, uid, image):
    return Feed(feed.name, [replace(e, image=image) if e.uid == uid else e for e in feed.events])


def hand_made(feed, uid, *, event_id=77, **extra):
    """A Discord event a person made for the same Meetup event (same title and time, no marker)."""
    return replace(bot_event(feed, uid, event_id=event_id, creator_id=555), description='Come along!', **extra)


class NoNetwork(unittest.TestCase):
    def setUp(self):
        for name in ('fetch_event_page', 'fetch_cover_image'):
            guard = mock.patch.object(meetup_events, name, side_effect=AssertionError('network used'))
            guard.start()
            self.addCleanup(guard.stop)


class ImageChoiceTests(unittest.TestCase):
    def test_real_page_gives_the_largest_listed_image(self):
        self.assertEqual(image_from_page(page('317653188.html')), MELCO_COVER)

    def test_pages_without_an_image(self):
        self.assertEqual(image_from_page(page('317650384.html')), '')  # truncated JSON-LD
        self.assertEqual(image_from_page(ld('{"@type": "Event", "name": "X"}')), '')
        self.assertEqual(best_image(None), '')
        self.assertEqual(best_image([None, 3, '']), '')

    def test_largest_wins_and_meetupstatic_is_preferred(self):
        self.assertEqual(best_image([IMAGES + '600x338.jpg', IMAGES + '1200x675.webp', IMAGES + '676x676.jpg']),
                         IMAGES + '1200x675.webp')
        self.assertEqual(best_image(['https://evil.example/4000x4000.jpg', IMAGES + '676x380.jpg']),
                         IMAGES + '676x380.jpg')
        # ImageObjects with width and height; equal area goes to the shape nearest 800x320.
        objects = [{'@type': 'ImageObject', 'url': IMAGES + 'a.jpg', 'width': 400, 'height': 400},
                   {'@type': 'ImageObject', 'contentUrl': IMAGES + 'b.jpg', 'width': '640', 'height': '250'}]
        self.assertEqual(best_image(objects), IMAGES + 'b.jpg')
        self.assertEqual(best_image(IMAGES + 'only.jpg'), IMAGES + 'only.jpg')

    def test_only_https_meetupstatic_hosts_are_downloaded(self):
        for url in (MELCO_COVER, 'https://meetupstatic.com/x.jpg', 'https://secure.meetupstatic.com/x.png'):
            self.assertTrue(cover_image_url(url), url)
        for url in ('http://secure-content.meetupstatic.com/x.jpg', 'https://evil.example/x.jpg',
                    'https://meetupstatic.com.evil.example/x.jpg', 'https://notmeetupstatic.com/x.jpg',
                    'https://secure-content.meetupstatic.com:8443/x.jpg', 'https://u:p@meetupstatic.com/x.jpg',
                    'https://www.meetup.com/x.jpg', '', None):
            self.assertFalse(cover_image_url(url), url)


class ImageDataTests(unittest.TestCase):
    def test_data_uri_for_each_allowed_type(self):
        self.assertEqual(image_data_uri(JPEG, 'image/jpeg'), 'data:image/jpeg;base64,' + base64.b64encode(JPEG).decode())
        self.assertTrue(image_data_uri(PNG, 'image/png; charset=binary').startswith('data:image/png;base64,'))
        self.assertTrue(image_data_uri(WEBP, 'image/webp').startswith('data:image/webp;base64,'))
        self.assertTrue(image_data_uri(b'GIF89a' + b'\x00' * 10, 'image/gif').startswith('data:image/gif;base64,'))

    def test_wrong_type_and_oversize_are_refused(self):
        for data, kind, reason in ((b'<html>', 'text/html', 'content type text/html'),
                                   (JPEG, '', 'content type (none)'),
                                   (b'<svg/>', 'image/svg+xml', 'content type image/svg+xml'),
                                   (PNG, 'image/jpeg', 'not a jpeg image'),
                                   (b'RIFF\x00\x00\x00\x00WAVE', 'image/webp', 'not a webp image'),
                                   (JPEG + b'\x00' * MAX_IMAGE_BYTES, 'image/jpeg', 'larger than 8 MB')):
            with self.subTest(kind=kind, reason=reason), self.assertRaisesRegex(VenueError, re.escape(reason)):
                image_data_uri(data, kind)


class FakeResponse:
    def __init__(self, status, body=b'', headers=None):
        self.status, self.body, self.headers, self.content = status, body, headers or {}, self

    async def iter_chunked(self, size):
        for start in range(0, len(self.body), size):
            yield self.body[start:start + size]

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class FakeSession:
    def __init__(self, responses):
        self.responses, self.requests = responses, []

    def get(self, url, **kwargs):
        self.requests.append((url, kwargs))
        return self.responses[url]


class CoverFetchTests(unittest.TestCase):
    def fetch(self, session, url=MELCO_COVER):
        return asyncio.run(fetch_cover_image(session, url))

    def test_downloads_with_timeout_and_no_automatic_redirects(self):
        moved = IMAGES + 'moved.jpg'
        session = FakeSession({MELCO_COVER: FakeResponse(302, headers={'Location': moved}),
                               moved: FakeResponse(200, JPEG, {'Content-Type': 'image/jpeg'})})
        self.assertEqual(self.fetch(session), (JPEG, 'image/jpeg'))
        options = session.requests[0][1]
        self.assertFalse(options['allow_redirects'])
        self.assertLessEqual(options['timeout'].total, 20)
        self.assertNotIn('webp', options['headers']['Accept'])

    def test_refuses_other_hosts_types_and_sizes(self):
        with self.assertRaisesRegex(VenueError, 'not a meetupstatic.com URL'):
            self.fetch(FakeSession({}), 'https://evil.example/x.jpg')
        away = FakeSession({MELCO_COVER: FakeResponse(302, headers={'Location': 'https://evil.example/x.jpg'})})
        with self.assertRaisesRegex(VenueError, 'not a meetupstatic.com URL'):
            self.fetch(away)
        self.assertEqual(len(away.requests), 1)
        cases = ((FakeResponse(200, b'<html>', {'Content-Type': 'text/html'}), 'content type text/html'),
                 (FakeResponse(200, b'', {'Content-Type': 'image/jpeg', 'Content-Length': str(MAX_IMAGE_BYTES + 1)}),
                  'larger than 8 MB'),
                 (FakeResponse(200, b'\xff' * (MAX_IMAGE_BYTES + 1), {'Content-Type': 'image/jpeg'}), 'larger than 8 MB'),
                 (FakeResponse(404), 'HTTP 404'))
        for response, reason in cases:
            with self.subTest(reason=reason), self.assertRaisesRegex(VenueError, re.escape(reason)):
                self.fetch(FakeSession({MELCO_COVER: response}))


class CoverLookupTests(NoNetwork):
    def test_image_comes_from_the_same_page_fetch(self):
        feed = real_feed()
        melco = url_of(feed, MELCO)
        fetch = FakeFetch({melco: page('317653188.html')})
        lookup = VenueLookup(fetch)
        filled = {e.uid: e for e in apply(lookup, feed).events}
        self.assertEqual(filled[MELCO].image, MELCO_COVER)
        self.assertEqual(fetch.calls.count(melco), 1)
        self.assertEqual(len(fetch.calls), len(feed.events))  # one fetch per page, venue and image together
        apply(lookup, feed, now=NOW + timedelta(minutes=60))
        self.assertEqual(fetch.calls.count(melco), 1)  # cached with the venue
        self.assertEqual(next(e for e in apply(lookup, feed).events if e.uid == MELCO).image, MELCO_COVER)

    def test_failed_page_keeps_the_last_image_and_says_why_when_none(self):
        feed = real_feed()
        melco = url_of(feed, MELCO)
        fetch = FakeFetch({melco: page('317653188.html')})
        lookup = VenueLookup(fetch, ttl=timedelta(0))
        apply(lookup, feed)
        fetch.fail.add(melco)
        events = {e.uid: e for e in apply(lookup, feed).events}
        self.assertEqual(events[MELCO].image, MELCO_COVER)
        other = next(e for e in events.values() if e.uid != MELCO and not e.image)
        self.assertEqual(plan_cover(other)[1], 'no image: page fetch failed: HTTP 404')

    def test_feed_location_still_reads_the_page_for_its_image(self):
        feed = real_feed()
        feed.events = [replace(e, location='Room 2') if e.uid == MELCO else e for e in feed.events]
        fetch = FakeFetch({url_of(feed, MELCO): page('317653188.html')})
        event = next(e for e in apply(VenueLookup(fetch), feed).events if e.uid == MELCO)
        self.assertEqual((event.location, event.venue, event.image), ('Room 2', '', MELCO_COVER))
        event = next(e for e in apply(VenueLookup(FakeFetch(fetch.pages), images=False), feed).events
                     if e.uid == MELCO)
        self.assertEqual(event.image, '')

    def test_venues_off_still_reads_images_without_setting_venues(self):
        feed = real_feed()
        fetch = FakeFetch({url_of(feed, MELCO): page('317653188.html')})
        events = {e.uid: e for e in apply(VenueLookup(fetch, venues=False), feed).events}
        self.assertEqual((events[MELCO].venue, events[MELCO].image), ('', MELCO_COVER))
        self.assertTrue(all(not e.venue_error for e in events.values()))


class CoverPlanTests(unittest.TestCase):
    def setUp(self):
        self.feed = with_image(real_feed(), MELCO, MELCO_COVER)

    def plan(self, existing=(), **options):
        return by_uid(plan_sync(self.feed, list(existing), bot_user_id=BOT_ID, now=NOW, **options))

    def test_create_carries_the_cover(self):
        item = self.plan()[MELCO]
        self.assertEqual((item.action, item.cover, item.cover_note), (CREATE, MELCO_COVER, ''))
        self.assertNotIn('image', item.payload)  # downloaded only when applied, by cover_fields

    def test_unchanged_image_is_not_sent_again(self):
        current = bot_event(self.feed, MELCO, event_id=1, image='abc123')
        item = self.plan([current], covers={1: MELCO_COVER})[MELCO]
        self.assertEqual((item.action, item.reason, item.cover), (SKIP, 'up to date', ''))
        self.assertEqual(item.cover_note, 'unchanged since last applied')

    def test_new_or_changed_image_updates_only_the_cover(self):
        current = bot_event(self.feed, MELCO, event_id=1)
        for covers, old in (({}, None), ({1: IMAGES + '676x380.jpg'}, IMAGES + '676x380.jpg')):
            with self.subTest(old=old):
                item = self.plan([current], covers=covers)[MELCO]
                self.assertEqual(item.action, UPDATE)
                self.assertEqual(item.changes, (('image', old, MELCO_COVER),))
                self.assertEqual(item.cover, MELCO_COVER)

    def test_missing_image_never_removes_a_cover(self):
        current = bot_event(self.feed, MELCO, event_id=1, image='abc123')
        self.feed = with_image(self.feed, MELCO, '')
        item = self.plan([current], covers={1: MELCO_COVER})[MELCO]
        self.assertEqual((item.action, item.cover), (SKIP, ''))

    def test_other_hosts_are_refused_in_the_plan(self):
        self.feed = with_image(self.feed, MELCO, 'https://evil.example/x.jpg')
        item = self.plan()[MELCO]
        self.assertEqual(item.cover, '')
        self.assertIn('not on meetupstatic.com', item.cover_note)

    def test_option_off_sends_no_covers(self):
        plan = self.plan(cover_images=False)
        self.assertTrue(all(not item.cover for item in plan.values()))
        self.assertIn('off', plan[MELCO].cover_note)

    def test_matched_hand_made_event_gets_a_cover_only_if_it_has_none(self):
        bare = hand_made(self.feed, MELCO)
        item = self.plan([bare])[MELCO]
        self.assertEqual((item.action, item.discord_event_id, item.cover), (MATCHED, 77, MELCO_COVER))
        self.assertIn('no cover', item.cover_note)
        covered = hand_made(self.feed, MELCO, image='theirs')
        item = self.plan([covered], covers={77: IMAGES + 'old.jpg'})[MELCO]
        self.assertEqual((item.action, item.cover), (MATCHED, ''))
        self.assertEqual(item.cover_note, 'hand-made event already has a cover; left alone')

    def test_matched_recurring_series_is_left_alone(self):
        series = hand_made(self.feed, MELCO, recurrence={'frequency': 2, 'interval': 1, 'by_weekday': [2]})
        item = self.plan([series])[MELCO]
        self.assertEqual((item.action, item.cover), (MATCHED, ''))
        self.assertIn('recurring series', item.cover_note)

    def test_review_shows_the_cover_it_would_use(self):
        near = replace(hand_made(self.feed, MELCO), start=hand_made(self.feed, MELCO).start + timedelta(hours=3))
        item = self.plan([near])[MELCO]
        self.assertEqual((item.action, item.cover), (REVIEW, MELCO_COVER))

    def test_discord_api_cover_hash_is_read(self):
        data = {'id': '5', 'name': 'X', 'scheduled_start_time': '2026-12-10T00:00:00+00:00', 'image': 'abc'}
        self.assertEqual(DiscordEvent.from_api(data).image, 'abc')
        self.assertIsNone(DiscordEvent.from_api({**data, 'image': None}).image)


class ApplyCoverTests(NoNetwork):
    def item(self, cover=MELCO_COVER):
        return meetup_events.PlanItem(CREATE, 'X', 'u', cover=cover)

    def test_cover_is_added_when_it_downloads(self):
        async def fetch(url):
            return JPEG, 'image/jpeg'
        fields, applied = asyncio.run(cover_fields(self.item(), {'name': 'X'}, fetch=fetch))
        self.assertEqual(fields, {'name': 'X', 'image': image_data_uri(JPEG, 'image/jpeg')})
        self.assertEqual(applied, MELCO_COVER)

    def test_fetch_failure_or_refusal_is_not_fatal(self):
        async def broken(url):
            raise TimeoutError()

        async def html(url):
            return b'<html>', 'text/html'
        for fetch in (broken, html):
            with self.subTest(fetch=fetch.__name__), self.assertLogs('occupancy_bot', 'WARNING'):
                fields, applied = asyncio.run(cover_fields(self.item(), {'name': 'X'}, fetch=fetch))
                self.assertEqual((fields, applied), ({'name': 'X'}, None))

    def test_non_meetupstatic_url_is_refused_without_fetching(self):
        calls = []

        async def fetch(url):
            calls.append(url)
            return JPEG, 'image/jpeg'
        self.assertEqual(asyncio.run(load_cover('https://evil.example/x.jpg', fetch=fetch)),
                         ('', 'refused: not a meetupstatic.com URL'))
        self.assertEqual(calls, [])
        self.assertEqual(asyncio.run(cover_fields(self.item(''), {'a': 1}, fetch=fetch)), ({'a': 1}, None))


class CoverStorageTests(unittest.TestCase):
    def test_applied_cover_is_remembered_per_event_and_forgotten_with_it(self):
        with TemporaryDirectory() as folder:
            store = MeetupEventMap(str(Path(folder) / 'map.sqlite3'))
            store.initialize()
            store.initialize()
            store.record(1, 'u', 10)
            store.record_cover(1, 10, IMAGES + 'a.jpg')
            store.record_cover(1, 10, MELCO_COVER)
            store.record_cover(2, 10, IMAGES + 'other-guild.jpg')
            self.assertEqual(store.covers(1), {10: MELCO_COVER})
            store.forget(1, 10)
            self.assertEqual((store.covers(1), store.covers(2)), ({}, {10: IMAGES + 'other-guild.jpg'}))


class CoverSettingsTests(unittest.TestCase):
    def test_option(self):
        self.assertTrue(meetup_settings({}).cover_images)
        self.assertTrue(meetup_settings({'meetup_sync_cover_images': None}).cover_images)
        self.assertFalse(meetup_settings({'meetup_sync_cover_images': False}).cover_images)
        with self.assertRaisesRegex(ValueError, 'meetup_sync_cover_images'):
            meetup_settings({'meetup_sync_cover_images': 'no'})
        text = CONFIG_YAML.read_text(encoding='utf-8')
        self.assertIn('meetup_sync_cover_images: true', text)
        self.assertIn('meetup_sync_cover_images: bool', text)
        self.assertIn('meetup_sync_cover_images', DOCS.read_text(encoding='utf-8'))


class CoverDryRunTests(NoNetwork):
    def run_cli(self, *args):
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(io.StringIO()):
            self.assertEqual(main(['--dry-run', '--ics', str(REAL_FEED), '--now', NOW.isoformat(), *args]), 0)
        return output.getvalue()

    def test_shows_each_cover_or_why_not(self):
        output = self.run_cli('--venues', str(PAGES))
        self.assertIn('Covers:   2 of 10 upcoming events have a Meetup image; 2 cover(s) would be sent', output)
        self.assertIn(f'Cover:    {MELCO_COVER}\n', output)
        self.assertIn('Cover:    none (no image on the Meetup page)', output)
        self.assertIn('Cover:    none (no image: page fetch failed: no saved page 317519901.html)', output)

    def test_check_covers_downloads_what_would_be_sent(self):
        async def fake(session, url):
            return JPEG, 'image/jpeg'
        with mock.patch.object(meetup_events, 'fetch_cover_image', side_effect=fake):
            output = self.run_cli('--venues', str(PAGES), '--check-covers')
        self.assertIn(f'{MELCO_COVER}  [download: ok, 0 KB image/jpeg]', output)

    def test_option_off_and_venues_off(self):
        with TemporaryDirectory() as folder:
            options = Path(folder) / 'options.json'
            options.write_text(json.dumps({'meetup_sync_cover_images': False}))
            output = self.run_cli('--venues', str(PAGES), '--options', str(options))
        self.assertIn('Covers:   off (meetup_sync_cover_images); 0 of 10 upcoming events have a Meetup image', output)
        self.assertIn('Cover:    none (cover images are off (meetup_sync_cover_images))', output)
        self.assertIn('Covers:   event pages not read, so no cover images', self.run_cli())

    def test_venues_option_off_still_reads_pages_for_covers(self):
        with TemporaryDirectory() as folder:
            options = Path(folder) / 'options.json'
            options.write_text(json.dumps({'meetup_fetch_venues': False}))
            output = self.run_cli('--venues', str(PAGES), '--options', str(options))
        self.assertIn('pages read for cover images only', output)
        self.assertIn(f'Cover:    {MELCO_COVER}', output)
        self.assertNotIn('(from page)', output)


if __name__ == '__main__':
    unittest.main()
