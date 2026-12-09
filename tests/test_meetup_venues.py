import asyncio
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import timedelta
import io
from pathlib import Path
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'addons' / 'cfmg_occupancy'))
import meetup_events
from meetup_events import (DEFAULT_LOCATION, UPDATE, Feed, VenueError, VenueLookup, discord_payload,
                           fetch_event_page, location_source, main, meetup_page_url, meetup_settings, parse_feed,
                           plan_sync, saved_pages, venue_from_page)
from test_meetup_events import BOT_ID, CONFIG_YAML, FIXTURES, NOW, REAL_FEED, WOODWORKING, bot_event, by_uid, real_feed


PAGES = FIXTURES / 'pages'
MELCO = 'event_317653188@meetup.com'
DIGITAL = 'event_316796979@meetup.com'
SHOP = 'Cape Fear Makers Guild, 808 S 17th Street, Wilmington, NC'
BREWERY = 'Flying Machine Brewing Company, 3130 Kitty Hawk Rd, Wilmington, NC'


def page(name):
    return (PAGES / name).read_bytes()


def ld(body):
    return f'<html><head><script type="application/ld+json">{body}</script></head></html>'


def event_json(location, mode='Offline'):
    import json
    return ld(json.dumps({'@context': 'https://schema.org', '@type': 'Event', 'name': 'X',
                          'url': 'https://www.meetup.com/cfmakers/events/1/',
                          'eventAttendanceMode': f'https://schema.org/{mode}EventAttendanceMode',
                          'location': location}))


class FakeFetch:
    """Stands in for the network: serves pages by URL and records each request."""

    def __init__(self, pages=None, fail=()):
        self.pages, self.fail, self.calls = pages or {}, set(fail), []

    async def __call__(self, url):
        self.calls.append(url)
        if url in self.fail:
            raise TimeoutError()
        if url not in self.pages:
            raise VenueError('HTTP 404')
        return self.pages[url]


def url_of(feed, uid):
    return next(e.url for e in feed.events if e.uid == uid)


def apply(lookup, feed, now=NOW):
    with redirect_stderr(io.StringIO()):
        return asyncio.run(lookup.apply(feed, now=now))


class NoNetwork(unittest.TestCase):
    def setUp(self):
        guard = mock.patch.object(meetup_events, 'fetch_event_page', side_effect=AssertionError('network used'))
        guard.start()
        self.addCleanup(guard.stop)


class VenueParsingTests(unittest.TestCase):
    def test_real_page_on_site(self):
        self.assertEqual(venue_from_page(page('317653188.html')), SHOP)

    def test_off_site_venue(self):
        self.assertEqual(venue_from_page(page('316796979.html')), BREWERY)

    def test_online_event_points_at_meetup(self):
        self.assertEqual(venue_from_page(page('900000001.html')),
                         'Online event: https://www.meetup.com/cfmakers/events/900000001/')
        self.assertEqual(venue_from_page(event_json({'@type': 'VirtualLocation'}, 'Online')),
                         'Online event: https://www.meetup.com/cfmakers/events/1/')

    def test_hybrid_event_keeps_the_place(self):
        place = {'@type': 'Place', 'name': 'Shop', 'address': {'streetAddress': '1 Main St'}}
        self.assertEqual(venue_from_page(event_json([place, {'@type': 'VirtualLocation'}], 'Mixed')),
                         'Shop, 1 Main St (also online)')

    def test_name_already_in_street_is_not_repeated(self):
        place = {'@type': 'Place', 'name': 'Flying Machine Brewing',
                 'address': {'streetAddress': 'Flying Machine Brewing, 3130 Kitty Hawk Rd'}}
        self.assertEqual(venue_from_page(event_json(place)), 'Flying Machine Brewing, 3130 Kitty Hawk Rd')
        self.assertEqual(venue_from_page(event_json({'name': ' The  Shop &amp; Co ', 'address': 'the shop & co'})),
                         'the shop & co')
        self.assertEqual(venue_from_page(event_json({'name': 'Only a name'})), 'Only a name')
        self.assertEqual(venue_from_page(event_json({'address': {'addressLocality': 'Wilmington',
                                                                 'addressRegion': 'NC'}})), 'Wilmington, NC')

    def test_missing_or_invalid_json_ld_gives_nothing(self):
        self.assertEqual(venue_from_page(page('317650384.html')), '')
        self.assertEqual(venue_from_page(b'<html><body>No structured data</body></html>'), '')
        self.assertEqual(venue_from_page(ld('{"@type": "Organization", "name": "Meetup"}')), '')
        self.assertEqual(venue_from_page(event_json(None)), '')
        self.assertEqual(venue_from_page(ld('[1, "x", null]')), '')

    def test_graph_and_type_lists_are_understood(self):
        body = ('{"@graph": [{"@type": "WebPage"}, {"@type": ["Event", "Thing"], '
                '"location": {"name": "Shop", "address": {"streetAddress": "1 Main St"}}}]}')
        self.assertEqual(venue_from_page(ld(body)), 'Shop, 1 Main St')

    def test_only_https_www_meetup_urls_are_fetchable(self):
        for url in ('https://www.meetup.com/cfmakers/events/317653188/', 'https://WWW.MEETUP.COM/x'):
            self.assertTrue(meetup_page_url(url), url)
        for url in ('http://www.meetup.com/cfmakers/events/1/', 'https://meetup.com/cfmakers/events/1/',
                    'https://www.meetup.com.evil.example/events/1/', 'https://user@www.meetup.com/events/1/',
                    'https://www.meetup.com:8443/events/1/', 'https://www.meetup.com:bad/', 'file:///etc/passwd',
                    '', None):
            self.assertFalse(meetup_page_url(url), url)


class VenueLookupTests(NoNetwork):
    def test_fills_venues_once_per_url_and_caches_across_runs(self):
        feed = real_feed()
        melco, digital = url_of(feed, MELCO), url_of(feed, DIGITAL)
        fetch = FakeFetch({melco: page('317653188.html'), digital: page('316796979.html')})
        lookup = VenueLookup(fetch, ttl=timedelta(hours=2))
        filled = apply(lookup, feed)
        events = {e.uid: e for e in filled.events}
        self.assertEqual((events[MELCO].venue, events[MELCO].venue_error), (SHOP, ''))
        self.assertEqual(events[DIGITAL].venue, BREWERY)
        self.assertEqual(len(fetch.calls), len(feed.events))
        self.assertEqual(len(set(fetch.calls)), len(fetch.calls))
        self.assertEqual(lookup.stats, {'fetched': 2, 'cached': 0, 'failed': 8, 'refused': 0})
        apply(lookup, feed, now=NOW + timedelta(minutes=60))
        self.assertEqual(len(fetch.calls), len(feed.events) + 8)  # Only the failures are retried.
        self.assertEqual(lookup.stats['cached'], 2)
        apply(lookup, feed, now=NOW + timedelta(hours=3))
        self.assertEqual(len(fetch.calls), 2 * len(feed.events) + 8)  # Venues expire after ttl.

    def test_location_fallback_order(self):
        feed = real_feed()
        melco = url_of(feed, MELCO)
        lookup = VenueLookup(FakeFetch({melco: page('317653188.html')}), images=False)
        feed.events = [replace(e, location='Room 2') if e.uid == WOODWORKING else e for e in feed.events]
        filled = {e.uid: e for e in apply(lookup, feed).events}
        self.assertNotIn(url_of(feed, WOODWORKING), lookup.fetch.calls)  # Feed LOCATION wins; no fetch.
        cases = [(WOODWORKING, DEFAULT_LOCATION, 'Room 2', 'feed'), (MELCO, '', SHOP, 'page'),
                 (DIGITAL, DEFAULT_LOCATION, DEFAULT_LOCATION, 'default'),
                 (DIGITAL, '', url_of(feed, DIGITAL), 'event URL')]
        for uid, default, location, source in cases:
            with self.subTest(uid=uid, default=default):
                event = filled[uid]
                self.assertEqual(discord_payload(event, default_location=default)['location'], location)
                self.assertEqual(location_source(event, default), source)

    def test_fetch_failure_is_logged_and_not_fatal(self):
        feed = real_feed()
        melco = url_of(feed, MELCO)
        lookup = VenueLookup(FakeFetch(fail={melco}))
        with self.assertLogs('occupancy_bot', 'WARNING') as logs:
            filled = asyncio.run(lookup.apply(feed, now=NOW))
        event = next(e for e in filled.events if e.uid == MELCO)
        self.assertEqual((event.venue, event.venue_error), ('', 'fetch failed: TimeoutError'))
        self.assertIn(melco, '\n'.join(logs.output))
        self.assertEqual(discord_payload(event, default_location=DEFAULT_LOCATION)['location'], DEFAULT_LOCATION)

    def test_failure_reuses_the_last_venue_found(self):
        feed = real_feed()
        digital = url_of(feed, DIGITAL)
        fetch = FakeFetch({digital: page('316796979.html')})
        lookup = VenueLookup(fetch, ttl=timedelta(0))
        apply(lookup, feed)
        fetch.fail.add(digital)
        event = next(e for e in apply(lookup, feed).events if e.uid == DIGITAL)
        self.assertEqual(event.venue, BREWERY)
        self.assertIn('using the last venue found', event.venue_error)

    def test_non_meetup_urls_are_refused_without_fetching(self):
        feed = real_feed()
        feed.events = [replace(e, url='https://evil.example/events/1/') if e.uid == MELCO else e for e in feed.events]
        fetch = FakeFetch()
        filled = {e.uid: e for e in apply(VenueLookup(fetch), feed).events}
        self.assertNotIn('https://evil.example/events/1/', fetch.calls)
        self.assertEqual(filled[MELCO].venue_error, 'refused: not a www.meetup.com URL')

    def test_past_cancelled_and_unreadable_events_are_not_fetched(self):
        feed = real_feed()
        first = feed.events[0]
        feed.events = [replace(first, uid='a', status='CANCELLED'), replace(first, uid='b', error='bad'),
                       replace(first, uid='c', url=''), first]
        fetch = FakeFetch()
        apply(VenueLookup(fetch), feed, now=first.end + timedelta(minutes=1))
        self.assertEqual(fetch.calls, [])

    def test_failed_lookup_keeps_the_bots_current_location(self):
        feed = real_feed()
        current = bot_event(feed, DIGITAL, location=BREWERY)
        failed = Feed(feed.name, [replace(e, venue_error='fetch failed: TimeoutError') if e.uid == DIGITAL else e
                                  for e in feed.events])
        plan = by_uid(plan_sync(failed, [current], bot_user_id=BOT_ID, now=NOW, default_location=DEFAULT_LOCATION))
        self.assertNotEqual(plan[DIGITAL].action, UPDATE)
        found = Feed(feed.name, [replace(e, venue=SHOP) if e.uid == DIGITAL else e for e in feed.events])
        plan = by_uid(plan_sync(found, [current], bot_user_id=BOT_ID, now=NOW, default_location=DEFAULT_LOCATION))
        self.assertEqual(plan[DIGITAL].action, UPDATE)
        self.assertEqual(plan[DIGITAL].changes, (('location', BREWERY, SHOP),))

    def test_saved_pages_fetcher(self):
        fetch = saved_pages(PAGES)
        self.assertEqual(asyncio.run(fetch('https://www.meetup.com/cfmakers/events/317653188/')),
                         page('317653188.html'))
        with self.assertRaises(VenueError):
            asyncio.run(fetch('https://www.meetup.com/cfmakers/events/404/'))


class FakeResponse:
    def __init__(self, status, body=b'', location=None):
        self.status, self.headers = status, ({'Location': location} if location else {})
        self.content = self

    async def iter_chunked(self, size):
        yield self.body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class FakeSession:
    def __init__(self, responses):
        self.responses, self.requests = responses, []

    def get(self, url, **kwargs):
        self.requests.append((url, kwargs))
        response = self.responses[url]
        response.body = getattr(response, 'body', b'')
        return response


class FetchTests(unittest.TestCase):
    def fetch(self, session, url):
        return asyncio.run(fetch_event_page(session, url))

    def test_redirects_are_followed_only_within_meetup(self):
        base = 'https://www.meetup.com/cfmakers/events/317653188'
        ok = FakeResponse(200)
        ok.body = b'page'
        session = FakeSession({base: FakeResponse(308, location='/cfmakers/events/317653188/'), base + '/': ok})
        self.assertEqual(self.fetch(session, base), b'page')
        url, options = session.requests[0]
        self.assertFalse(options['allow_redirects'])
        self.assertIn('CFMG', options['headers']['User-Agent'])
        self.assertLessEqual(options['timeout'].total, 20)
        away = FakeSession({base: FakeResponse(302, location='https://evil.example/')})
        with self.assertRaisesRegex(VenueError, 'not a www.meetup.com URL'):
            self.fetch(away, base)
        self.assertEqual(len(away.requests), 1)

    def test_refuses_other_hosts_errors_and_loops(self):
        with self.assertRaises(VenueError):
            self.fetch(FakeSession({}), 'https://example.com/events/1/')
        url = 'https://www.meetup.com/x/'
        with self.assertRaisesRegex(VenueError, 'HTTP 503'):
            self.fetch(FakeSession({url: FakeResponse(503)}), url)
        with self.assertRaisesRegex(VenueError, 'too many redirects'):
            self.fetch(FakeSession({url: FakeResponse(301, location=url)}), url)


class VenueSettingsTests(unittest.TestCase):
    def test_fetch_venues_option(self):
        self.assertTrue(meetup_settings({}).fetch_venues)
        self.assertTrue(meetup_settings({'meetup_fetch_venues': None}).fetch_venues)
        self.assertFalse(meetup_settings({'meetup_fetch_venues': False}).fetch_venues)
        with self.assertRaises(ValueError):
            meetup_settings({'meetup_fetch_venues': 'yes'})
        text = CONFIG_YAML.read_text(encoding='utf-8')
        self.assertIn('meetup_fetch_venues: true', text)
        self.assertIn('meetup_fetch_venues: bool', text)


class VenueDryRunTests(NoNetwork):
    def run_cli(self, *args):
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(io.StringIO()):
            self.assertEqual(main(['--dry-run', '--ics', str(REAL_FEED), '--now', NOW.isoformat(), *args]), 0)
        return output.getvalue()

    def test_saved_pages_show_where_each_location_came_from(self):
        output = self.run_cli('--venues', str(PAGES))
        self.assertIn(f'Venues:   saved pages in {PAGES} (3 fetched, 0 cached, 7 failed, 0 refused)', output)
        self.assertIn(f'Where:    {SHOP}  (from page)', output)
        self.assertIn(f'NOT THE SHOP: {BREWERY}  (from page)', output)
        self.assertIn(f'{DEFAULT_LOCATION}  (from default; page fetch failed: no saved page 317519901.html)', output)
        self.assertIn('1 of 10 not at the default location', output)

    def test_ics_runs_are_offline_by_default(self):
        output = self.run_cli()
        self.assertIn('Venues:   not looked up', output)
        self.assertIn(f'Where:    {DEFAULT_LOCATION}  (from default)', output)
        self.assertIn('0 of 10 not at the default location', output)

    def test_option_off_and_bad_venues_argument(self):
        with mock.patch.object(meetup_events, 'VenueLookup', side_effect=AssertionError('lookup used')):
            from tempfile import TemporaryDirectory
            import json
            with TemporaryDirectory() as folder:
                options = Path(folder) / 'options.json'
                options.write_text(json.dumps({'meetup_fetch_venues': False, 'meetup_sync_cover_images': False}))
                output = io.StringIO()
                with redirect_stdout(output), mock.patch.object(meetup_events, '_download',
                                                                return_value=REAL_FEED.read_bytes()):
                    main(['--dry-run', '--options', str(options), '--now', NOW.isoformat()])
        self.assertIn('Venues:   not looked up', output.getvalue())
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            self.run_cli('--venues', '/no/such/folder')


if __name__ == '__main__':
    unittest.main()
