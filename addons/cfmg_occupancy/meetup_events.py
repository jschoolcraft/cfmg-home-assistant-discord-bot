"""Meetup iCal feed to Discord scheduled events: parsing, a sync plan, and a dry-run CLI.

The plan is computed without touching Discord. Applying it is left to the bot once the
sync is approved; see docs/meetup-sync.md.
"""

from __future__ import annotations

import argparse
import asyncio
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta, timezone
import json
from pathlib import Path
import re
import sqlite3
import sys
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


DEFAULT_ICAL_URL = 'https://www.meetup.com/cape-fear-makers-guild-meetup-group/events/ical/'
DEFAULT_TIMEZONE = 'America/New_York'
DEFAULT_INTERVAL_MINUTES = 60
DEFAULT_LOCATION = 'Cape Fear Makers Guild, 808 S 17th Street, Wilmington, NC'
MAX_FEED_BYTES = 1024 * 1024
MAX_NAME = 100
MAX_DESCRIPTION = 1000
MAX_LOCATION = 100
DEFAULT_DURATION = timedelta(hours=1)
MARKER_PREFIX = 'Meetup sync ID: '
_MARKER = re.compile(r'^' + re.escape(MARKER_PREFIX) + r'(\S+)\s*$', re.MULTILINE)
_DURATION = re.compile(r'([+-])?P(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?')

# Discord guild scheduled event values.
ENTITY_EXTERNAL = 3
PRIVACY_GUILD_ONLY = 2
STATUS_SCHEDULED, STATUS_ACTIVE, STATUS_COMPLETED, STATUS_CANCELED = 1, 2, 3, 4


class FeedError(ValueError):
    """The iCal feed could not be fetched or understood."""


# ---------------------------------------------------------------- iCal parsing

def unfold(raw):
    """Split iCal bytes into logical lines (RFC 5545 3.1).

    Folding happens on octets, so a continuation can split a UTF-8 character. Unfold the
    bytes first and decode each logical line afterwards.
    """
    if isinstance(raw, str):
        raw = raw.encode('utf-8')
    raw = raw.removeprefix(b'\xef\xbb\xbf').replace(b'\r\n', b'\n').replace(b'\r', b'\n')
    lines = []
    for physical in raw.split(b'\n'):
        if physical[:1] in (b' ', b'\t') and lines:
            lines[-1] += physical[1:]
        elif physical:
            lines.append(physical)
    return [line.decode('utf-8', errors='replace') for line in lines]


def parse_content_line(line):
    """Return (NAME, {PARAM: value}, value), respecting quoted parameter values."""
    params = {}
    position, quoted = 0, False
    for position, character in enumerate(line):
        if character == '"':
            quoted = not quoted
        elif character == ':' and not quoted:
            break
    else:
        raise FeedError('An iCal content line has no value.')
    head, value = line[:position], line[position + 1:]
    parts = re.findall(r'(?:[^;"]|"[^"]*")+', head)
    name = parts[0].strip().upper() if parts else ''
    for part in parts[1:]:
        key, _, param_value = part.partition('=')
        params[key.strip().upper()] = param_value.strip().strip('"')
    return name, params, value


def unescape_text(value):
    """Undo TEXT escaping: \\n, \\N, \\, \\; and \\\\ (RFC 5545 3.3.11)."""
    return re.sub(r'\\([nN,;\\])', lambda m: '\n' if m.group(1) in 'nN' else m.group(1), value)


def zone(name, aliases=None):
    name = (aliases or {}).get(name, name)
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return None


def parse_datetime(value, params, *, default_tz, aliases=None):
    """Return (aware datetime, is_all_day) for DATE, UTC, TZID and floating values."""
    value = value.strip()
    if params.get('VALUE', '').upper() == 'DATE' or re.fullmatch(r'\d{8}', value):
        day = datetime.strptime(value, '%Y%m%d').date()
        return datetime.combine(day, time(), default_tz), True
    if value.endswith('Z'):
        return datetime.strptime(value[:-1], '%Y%m%dT%H%M%S').replace(tzinfo=timezone.utc), False
    local = datetime.strptime(value, '%Y%m%dT%H%M%S')
    tz = default_tz
    if 'TZID' in params:
        tz = zone(params['TZID'], aliases)
        if tz is None:
            raise FeedError(f'unknown time zone {params["TZID"]!r}')
    # zoneinfo resolves DST gaps and overlaps with fold=0, the earlier offset.
    return local.replace(tzinfo=tz), False


def parse_duration(value):
    match = _DURATION.fullmatch(value.strip())
    if not match or not any(match.groups()[1:]):
        raise FeedError(f'invalid duration {value!r}')
    sign, weeks, days, hours, minutes, seconds = match.groups()
    delta = timedelta(weeks=int(weeks or 0), days=int(days or 0), hours=int(hours or 0),
                      minutes=int(minutes or 0), seconds=int(seconds or 0))
    return -delta if sign == '-' else delta


@dataclass(frozen=True)
class MeetupEvent:
    uid: str
    name: str
    description: str
    start: datetime
    end: datetime
    location: str = ''
    url: str = ''
    status: str = 'CONFIRMED'
    all_day: bool = False
    recurring: bool = False
    error: str = ''


@dataclass
class Feed:
    name: str = ''
    events: list = field(default_factory=list)


def parse_feed(raw, *, default_timezone=DEFAULT_TIMEZONE):
    """Parse VEVENTs from iCal bytes. Unparseable events are kept with an error to report."""
    lines = unfold(raw)
    if not lines or lines[0].strip().upper() != 'BEGIN:VCALENDAR':
        raise FeedError('The response is not an iCal calendar.')
    feed = Feed()
    calendar_tz = None
    aliases = {}
    stack, properties, tzid = [], None, None
    for line in lines:
        try:
            name, params, value = parse_content_line(line)
        except FeedError:
            continue
        if name == 'BEGIN':
            stack.append(value.strip().upper())
            if stack[-1] == 'VEVENT':
                properties = {}
            continue
        if name == 'END':
            component = stack.pop() if stack else ''
            if component == 'VEVENT' and properties is not None:
                feed.events.append(properties)
                properties = None
            continue
        current = stack[-1] if stack else ''
        if current == 'VCALENDAR':
            if name in ('X-WR-CALNAME', 'NAME') and not feed.name:
                feed.name = unescape_text(value).strip()
            elif name == 'X-WR-TIMEZONE':
                calendar_tz = zone(value.strip())
        elif current == 'VTIMEZONE':
            if name == 'TZID':
                tzid = value.strip()
            elif name == 'X-LIC-LOCATION' and tzid:
                aliases[tzid] = value.strip()
        elif current == 'VEVENT' and properties is not None:
            properties.setdefault(name, (params, value))
    default_tz = calendar_tz or zone(default_timezone) or timezone.utc
    feed.events = [_event(properties, default_tz, aliases) for properties in feed.events]
    return feed


def _text(properties, name):
    return unescape_text(properties[name][1]).strip() if name in properties else ''


def _event(properties, default_tz, aliases):
    uid = _text(properties, 'UID')
    if 'RECURRENCE-ID' in properties:
        uid = f"{uid}#{properties['RECURRENCE-ID'][1].strip()}"
    name = ' '.join(_text(properties, 'SUMMARY').split())
    base = {'uid': uid, 'name': name, 'description': _text(properties, 'DESCRIPTION'),
            'location': ' '.join(_text(properties, 'LOCATION').split()),
            'url': properties['URL'][1].strip() if 'URL' in properties else '',
            'status': _text(properties, 'STATUS').upper() or 'CONFIRMED',
            'recurring': 'RRULE' in properties or 'RDATE' in properties}
    epoch = datetime.fromtimestamp(0, timezone.utc)
    if not uid:
        return MeetupEvent(start=epoch, end=epoch, error='no UID', **base)
    if 'DTSTART' not in properties:
        return MeetupEvent(start=epoch, end=epoch, error='no start time', **base)
    try:
        start, all_day = parse_datetime(properties['DTSTART'][1], properties['DTSTART'][0],
                                        default_tz=default_tz, aliases=aliases)
        if 'DTEND' in properties:
            end, _ = parse_datetime(properties['DTEND'][1], properties['DTEND'][0],
                                    default_tz=default_tz, aliases=aliases)
        elif 'DURATION' in properties:
            end = _add_duration(start, parse_duration(properties['DURATION'][1]))
        else:
            end = _add_duration(start, timedelta(days=1)) if all_day else start + DEFAULT_DURATION
    except (FeedError, ValueError) as error:
        return MeetupEvent(start=epoch, end=epoch, error=str(error), **base)
    if end <= start:
        end = start + DEFAULT_DURATION
    return MeetupEvent(start=start, end=end, all_day=all_day, **base)


def _add_duration(start, delta):
    # Whole days are calendar days in local time, so a day spanning DST keeps its wall time.
    whole_days = timedelta(days=delta.days)
    local = (start.replace(tzinfo=None) + whole_days).replace(tzinfo=start.tzinfo)
    return local + (delta - whole_days)


# ---------------------------------------------------------------- Discord shape

def _clip(text, limit):
    return text if len(text) <= limit else text[:limit - 1].rstrip() + '…'


def discord_payload(event, *, calendar_name='', default_location=''):
    """The Discord scheduled event fields the sync manages for one Meetup event."""
    body = event.description
    if calendar_name and body.startswith(calendar_name):
        body = body[len(calendar_name):].lstrip('\n')  # Meetup repeats the group name first.
    tail = '\n\n'.join(part for part in (event.url, MARKER_PREFIX + event.uid) if part)
    room = MAX_DESCRIPTION - len(tail) - 2
    body = _clip(body.strip(), room) if room > 1 else ''
    description = (body + '\n\n' + tail) if body else tail
    location = event.location or default_location or event.url or 'See Meetup'
    return {
        'name': _clip(event.name or 'Meetup event', MAX_NAME),
        'description': description[:MAX_DESCRIPTION],
        'scheduled_start_time': event.start.astimezone(timezone.utc),
        'scheduled_end_time': event.end.astimezone(timezone.utc),
        'location': _clip(location, MAX_LOCATION),
        'entity_type': ENTITY_EXTERNAL,
        'privacy_level': PRIVACY_GUILD_ONLY,
    }


def marker_uid(description):
    found = _MARKER.findall(description or '')
    return found[-1] if found else None


def _instant(value):
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    else:
        return None
    return parsed.replace(tzinfo=parsed.tzinfo or timezone.utc).astimezone(timezone.utc).replace(microsecond=0)


@dataclass(frozen=True)
class DiscordEvent:
    """The fields of an existing Discord scheduled event the plan reads."""

    id: int
    creator_id: int | None
    name: str
    description: str
    start: datetime | None
    end: datetime | None
    location: str
    status: int = STATUS_SCHEDULED

    @classmethod
    def from_api(cls, data):
        """Build from Discord API JSON (the dry-run fixture uses the same shape)."""
        metadata = data.get('entity_metadata') or {}
        creator = data.get('creator_id')
        return cls(id=int(data['id']), creator_id=int(creator) if creator else None,
                   name=data.get('name', ''), description=data.get('description') or '',
                   start=_instant(data.get('scheduled_start_time')),
                   end=_instant(data.get('scheduled_end_time')),
                   location=metadata.get('location') or '', status=int(data.get('status', STATUS_SCHEDULED)))


# ---------------------------------------------------------------- sync plan

CREATE, UPDATE, CANCEL, SKIP = 'CREATE', 'UPDATE', 'CANCEL', 'SKIP'
_COMPARED = (('name', 'name'), ('description', 'description'), ('scheduled_start_time', 'start'),
             ('scheduled_end_time', 'end'), ('location', 'location'))


@dataclass(frozen=True)
class PlanItem:
    action: str
    name: str
    uid: str | None = None
    discord_event_id: int | None = None
    payload: dict | None = None
    changes: tuple = ()
    reason: str = ''
    start: datetime | None = None


def _differences(payload, existing):
    changes = []
    for key, attribute in _COMPARED:
        old, new = getattr(existing, attribute), payload[key]
        if isinstance(new, datetime):
            new = new.replace(microsecond=0)
        elif isinstance(new, str):
            old, new = (old or '').strip(), new.strip()
        if old != new:
            changes.append((key, old, new))
    return tuple(changes)


def plan_sync(feed, existing, *, bot_user_id, now, uid_map=None, default_location=''):
    """Compare the feed to Discord's scheduled events and return a list of PlanItems.

    existing: DiscordEvents for the guild. uid_map: {discord_event_id: uid} from SQLite.
    Only events created by bot_user_id are ever updated or cancelled.
    """
    uid_map = uid_map or {}
    now = now.astimezone(timezone.utc)
    plan = []
    owned = {}
    for event in sorted(existing, key=lambda e: e.id):
        if event.creator_id != bot_user_id:
            if marker_uid(event.description):
                plan.append(PlanItem(SKIP, event.name, marker_uid(event.description), event.id,
                                     reason='has a Meetup marker but was not created by the bot; left alone',
                                     start=event.start))
            continue
        uid = uid_map.get(event.id) or marker_uid(event.description)
        if uid is None:
            continue  # The bot's other scheduled events are not part of this sync.
        if uid in owned:
            if event.status == STATUS_SCHEDULED and event.start and event.start > now:
                plan.append(PlanItem(CANCEL, event.name, uid, event.id, reason='duplicate of '
                                     f'Discord event {owned[uid].id}', start=event.start))
            continue
        owned[uid] = event

    seen = set()
    for item in sorted(feed.events, key=lambda e: (e.start, e.uid)):
        if item.error:
            plan.append(PlanItem(SKIP, item.name or '(untitled)', item.uid or None,
                                 reason=f'unreadable feed entry: {item.error}'))
            continue
        if item.uid in seen:
            plan.append(PlanItem(SKIP, item.name, item.uid, reason='duplicate UID in feed', start=item.start))
            continue
        seen.add(item.uid)
        current = owned.get(item.uid)
        current_id = current.id if current else None
        if item.recurring:
            plan.append(PlanItem(SKIP, item.name, item.uid, current_id, start=item.start,
                                 reason='recurring rule in feed; only expanded occurrences are synced'))
            continue
        if item.status == 'CANCELLED':
            if current and current.status == STATUS_SCHEDULED and current.start and current.start > now:
                plan.append(PlanItem(CANCEL, current.name, item.uid, current_id,
                                     reason='cancelled on Meetup', start=item.start))
            else:
                plan.append(PlanItem(SKIP, item.name, item.uid, current_id, start=item.start,
                                     reason='cancelled on Meetup; nothing to cancel in Discord'))
            continue
        if item.end <= now:
            plan.append(PlanItem(SKIP, item.name, item.uid, current_id, reason='past event', start=item.start))
            continue
        if current and current.status in (STATUS_CANCELED, STATUS_COMPLETED):
            plan.append(PlanItem(SKIP, item.name, item.uid, current_id, start=item.start,
                                 reason='the bot\'s Discord event was cancelled or ended in Discord; left alone'))
            continue
        if current and (current.status == STATUS_ACTIVE or (current.start and current.start <= now)):
            plan.append(PlanItem(SKIP, item.name, item.uid, current_id, reason='already started', start=item.start))
            continue
        if item.start <= now:
            plan.append(PlanItem(SKIP, item.name, item.uid, reason='already started; Discord needs a future start',
                                 start=item.start))
            continue
        payload = discord_payload(item, calendar_name=feed.name, default_location=default_location)
        if current is None:
            plan.append(PlanItem(CREATE, payload['name'], item.uid, payload=payload, start=item.start))
            continue
        changes = _differences(payload, current)
        if changes:
            plan.append(PlanItem(UPDATE, payload['name'], item.uid, current_id, payload, changes, start=item.start))
        else:
            plan.append(PlanItem(SKIP, payload['name'], item.uid, current_id, reason='up to date', start=item.start))

    for uid, event in owned.items():
        if uid in seen:
            continue
        if event.status != STATUS_SCHEDULED:
            continue
        if event.start is None or event.start <= now:
            plan.append(PlanItem(SKIP, event.name, uid, event.id, start=event.start,
                                 reason='gone from the feed but already started or past; left alone'))
            continue
        if not seen:
            plan.append(PlanItem(SKIP, event.name, uid, event.id, start=event.start,
                                 reason='feed has no readable events; refusing to cancel'))
            continue
        plan.append(PlanItem(CANCEL, event.name, uid, event.id, reason='no longer in the Meetup feed',
                             start=event.start))
    order = {CREATE: 0, UPDATE: 1, CANCEL: 2, SKIP: 3}
    far = datetime.max.replace(tzinfo=timezone.utc)
    return sorted(plan, key=lambda p: (order[p.action], p.start or far, p.name))


# ---------------------------------------------------------------- storage

class MeetupEventMap:
    """Maps Meetup UIDs to the Discord scheduled events the bot created for them."""

    def __init__(self, path):
        self.path = path

    def initialize(self):
        with closing(sqlite3.connect(self.path)) as database, database:
            database.executescript('''
                BEGIN IMMEDIATE;
                CREATE TABLE IF NOT EXISTS meetup_discord_events (
                    guild_id INTEGER NOT NULL,
                    uid TEXT NOT NULL,
                    discord_event_id INTEGER NOT NULL UNIQUE,
                    PRIMARY KEY (guild_id, uid)
                );
                COMMIT;
            ''')

    def record(self, guild_id, uid, discord_event_id):
        with closing(sqlite3.connect(self.path)) as database, database:
            database.execute('''
                INSERT INTO meetup_discord_events (guild_id, uid, discord_event_id) VALUES (?, ?, ?)
                ON CONFLICT (guild_id, uid) DO UPDATE SET discord_event_id = excluded.discord_event_id
            ''', (guild_id, uid, discord_event_id))

    def forget(self, guild_id, discord_event_id):
        with closing(sqlite3.connect(self.path)) as database, database:
            database.execute('DELETE FROM meetup_discord_events WHERE guild_id = ? AND discord_event_id = ?',
                             (guild_id, discord_event_id))

    def by_discord_id(self, guild_id):
        with closing(sqlite3.connect(self.path)) as database:
            return dict(database.execute('''
                SELECT discord_event_id, uid FROM meetup_discord_events WHERE guild_id = ?
            ''', (guild_id,)).fetchall())


# ---------------------------------------------------------------- configuration

@dataclass(frozen=True)
class MeetupSettings:
    enabled: bool
    ical_url: str
    announce_channel_id: int | None
    interval_minutes: int
    default_location: str


def meetup_settings(configuration):
    url = configuration.get('meetup_ical_url') or DEFAULT_ICAL_URL
    if not isinstance(url, str) or not re.fullmatch(r'https://[^\s]+', url.strip()):
        raise ValueError('meetup_ical_url must be an https URL.')
    channel = str(configuration.get('meetup_announce_channel_id') or '').strip()
    if channel and (not channel.isdigit() or int(channel) <= 0):
        raise ValueError('meetup_announce_channel_id must be a Discord channel ID.')
    interval = configuration.get('meetup_sync_interval_minutes', DEFAULT_INTERVAL_MINUTES)
    if type(interval) is not int or not 15 <= interval <= 1440:
        raise ValueError('meetup_sync_interval_minutes must be a whole number from 15 to 1440.')
    location = configuration.get('meetup_default_location', DEFAULT_LOCATION)
    if location is None:
        location = ''
    if not isinstance(location, str):
        raise ValueError('meetup_default_location must be text.')
    return MeetupSettings(enabled=configuration.get('meetup_sync_enabled') is True, ical_url=url.strip(),
                          announce_channel_id=int(channel) if channel else None,
                          interval_minutes=interval, default_location=' '.join(location.split()))


# ---------------------------------------------------------------- fetching

async def fetch_feed(session, url):
    import aiohttp

    async with session.get(url, timeout=aiohttp.ClientTimeout(total=20, connect=5),
                           headers={'Accept': 'text/calendar'}) as response:
        if response.status != 200:
            raise FeedError(f'The Meetup feed returned HTTP {response.status}.')
        data = bytearray()
        async for chunk in response.content.iter_chunked(64 * 1024):
            data.extend(chunk)
            if len(data) > MAX_FEED_BYTES:
                raise FeedError('The Meetup feed is unexpectedly large.')
    return bytes(data)


async def _download(url):
    import aiohttp

    async with aiohttp.ClientSession() as session:
        return await fetch_feed(session, url)


# ---------------------------------------------------------------- dry run

def _when(start, end, tz, all_day=False):
    if start is None:
        return 'unknown time'
    start, end = start.astimezone(tz), end.astimezone(tz) if end else None
    if all_day:
        return start.strftime('%a %b %-d %Y (all day)')
    text = start.strftime('%a %b %-d %Y %-I:%M %p')
    if end:
        text += end.strftime(' – %-I:%M %p %Z') if end.date() == start.date() else end.strftime(' – %a %b %-d %-I:%M %p %Z')
    return text


def _show(value, tz):
    if isinstance(value, datetime):
        return value.astimezone(tz).strftime('%Y-%m-%d %-I:%M %p %Z')
    if value is None:
        return '(none)'
    text = str(value).replace('\n', '⏎')
    return repr(text if len(text) <= 70 else text[:67] + '...')


def render_plan(plan, *, tz, feed_events, existing_count, source, now, settings=None):
    events = {e.uid: e for e in feed_events}
    lines = ['Meetup → Discord scheduled events: sync plan (DRY RUN, nothing was changed)',
             f'Feed:     {source} ({len(feed_events)} events)',
             f'Discord:  {existing_count} existing scheduled events',
             f'Now:      {_show(now, tz)}']
    if settings is not None:
        lines.append(f'Sync:     enabled={str(settings.enabled).lower()}, every {settings.interval_minutes} min, '
                     f'announce channel: {settings.announce_channel_id or "(none)"}')
    lines.append('')
    for item in plan:
        meetup = events.get(item.uid)
        lines.append(f'{item.action:<7} {item.name}')
        if item.action == CREATE:
            p = item.payload
            lines.append(f'        When:     {_when(p["scheduled_start_time"], p["scheduled_end_time"], tz, meetup.all_day)}')
            lines.append(f'        Where:    {p["location"]}' + ('' if meetup.location else '  (feed has no LOCATION)'))
            lines.append(f'        Details:  {len(p["description"])}/{MAX_DESCRIPTION} chars, {meetup.url or "no URL"}')
        elif item.action == UPDATE:
            lines.append(f'        Discord event {item.discord_event_id}')
            for key, old, new in item.changes:
                lines.append(f'        {key}: {_show(old, tz)} → {_show(new, tz)}')
        elif item.action == CANCEL:
            lines.append(f'        Discord event {item.discord_event_id}, {_when(item.start, None, tz)}: {item.reason}')
        else:
            when = f'{_when(item.start, None, tz)}: ' if item.start else ''
            lines.append(f'        {when}{item.reason}')
        lines.append(f'        UID: {item.uid or "(none)"}')
    counts = {action: sum(1 for item in plan if item.action == action) for action in (CREATE, UPDATE, CANCEL, SKIP)}
    lines += ['', 'Summary: ' + ', '.join(f'{count} {action.lower()}' for action, count in counts.items())]
    return '\n'.join(lines) + '\n'


def load_fixture(path):
    """Read existing Discord events: a list of API objects, or {"bot_user_id", "events"}."""
    data = json.loads(Path(path).read_text(encoding='utf-8'))
    bot_user_id = None
    if isinstance(data, dict):
        bot_user_id = int(data['bot_user_id']) if data.get('bot_user_id') else None
        data = data.get('events', [])
    if not isinstance(data, list):
        raise ValueError('The fixture must be a list of Discord scheduled events.')
    return bot_user_id, [DiscordEvent.from_api(item) for item in data]


def main(argv=None):
    parser = argparse.ArgumentParser(prog='python -m meetup_events',
                                     description='Show how the Meetup feed would sync to Discord scheduled events.')
    parser.add_argument('--dry-run', action='store_true', required=True,
                        help='Required. Compute and print the plan; never contacts Discord.')
    parser.add_argument('--url', help='iCal feed URL (default: options file, then the CFMG Meetup feed)')
    parser.add_argument('--ics', help='Read the feed from this file instead of fetching it')
    parser.add_argument('--existing', help='JSON fixture of existing Discord scheduled events (default: none)')
    parser.add_argument('--bot-user-id', type=int, help='Bot user ID that owns synced events (or set it in the fixture)')
    parser.add_argument('--map-db', help='Read UID mappings from this SQLite file (read-only)')
    parser.add_argument('--guild-id', type=int, default=0, help='Guild ID for --map-db lookups')
    parser.add_argument('--options', help='Home Assistant options.json to read meetup_* settings from')
    parser.add_argument('--now', help='Pretend the current time is this ISO 8601 timestamp')
    parser.add_argument('--timezone', default=DEFAULT_TIMEZONE, help='Time zone for display (default: %(default)s)')
    args = parser.parse_args(argv)

    configuration = {}
    if args.options:
        configuration = json.loads(Path(args.options).read_text(encoding='utf-8'))
    settings = meetup_settings(configuration)
    url = args.url or settings.ical_url
    now = _instant(args.now) if args.now else datetime.now(timezone.utc).replace(microsecond=0)
    tz = ZoneInfo(args.timezone)

    if args.ics:
        raw, source = Path(args.ics).read_bytes(), args.ics
    else:
        raw, source = asyncio.run(_download(url)), url
    feed = parse_feed(raw)

    bot_user_id, existing = (None, [])
    if args.existing:
        bot_user_id, existing = load_fixture(args.existing)
    bot_user_id = args.bot_user_id or bot_user_id or 0
    uid_map = {}
    if args.map_db:
        with closing(sqlite3.connect(f'file:{args.map_db}?mode=ro', uri=True)) as database:
            uid_map = dict(database.execute('SELECT discord_event_id, uid FROM meetup_discord_events '
                                            'WHERE guild_id = ?', (args.guild_id,)).fetchall())

    plan = plan_sync(feed, existing, bot_user_id=bot_user_id, now=now, uid_map=uid_map,
                     default_location=settings.default_location)
    sys.stdout.write(render_plan(plan, tz=tz, feed_events=feed.events, existing_count=len(existing),
                                 source=source, now=now, settings=settings if args.options else None))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
