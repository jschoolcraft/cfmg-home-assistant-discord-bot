"""Meetup iCal feed to Discord scheduled events: parsing, a sync plan, and a dry-run CLI.

The plan is computed without touching Discord. Applying it is left to the bot once the
sync is approved; see docs/meetup-sync.md.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
from contextlib import closing
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta, timezone
from html import unescape as html_unescape
import json
import logging
from pathlib import Path
import re
import sqlite3
import sys
from urllib.parse import urljoin, urlsplit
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


CREATE, UPDATE, CANCEL, MATCHED, REVIEW, SKIP = 'CREATE', 'UPDATE', 'CANCEL', 'MATCHED', 'REVIEW', 'SKIP'
ACTIONS = (CREATE, UPDATE, CANCEL, MATCHED, REVIEW, SKIP)

LOG = logging.getLogger('occupancy_bot')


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
    venue: str = ''            # From the event's Meetup page (see VenueLookup); the feed has no LOCATION.
    venue_error: str = ''      # Why the page lookup failed, if it did.
    image: str = ''            # Cover image URL from the same page (see best_image).
    image_error: str = ''      # Why the page gave no image, if its fetch failed.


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
    location = event.location or event.venue or default_location or event.url or 'See Meetup'
    return {
        'name': _clip(event.name or 'Meetup event', MAX_NAME),
        'description': description[:MAX_DESCRIPTION],
        'scheduled_start_time': event.start.astimezone(timezone.utc),
        'scheduled_end_time': event.end.astimezone(timezone.utc),
        'location': _clip(location, MAX_LOCATION),
        'entity_type': ENTITY_EXTERNAL,
        'privacy_level': PRIVACY_GUILD_ONLY,
    }


def location_source(event, default_location=''):
    """Where discord_payload takes the location from: feed, page, default, event URL or placeholder."""
    if event.location:
        return 'feed'
    if event.venue:
        return 'page'
    if default_location:
        return 'default'
    return 'event URL' if event.url else 'placeholder'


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
class SeriesException:
    """One changed or cancelled occurrence of a recurring Discord event."""

    original: datetime          # when the series would have put this occurrence (UTC)
    start: datetime | None      # new start, or None if unchanged
    end: datetime | None
    canceled: bool = False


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
    recurrence: dict | None = None     # Discord recurrence_rule, as the API returns it
    exceptions: tuple = ()             # SeriesException per changed occurrence
    image: str | None = None           # cover image hash; None when the event has no cover

    @classmethod
    def from_api(cls, data):
        """Build from Discord API JSON (the dry-run fixture uses the same shape)."""
        metadata = data.get('entity_metadata') or {}
        creator = data.get('creator_id')
        exceptions = []
        # Discord returns changed occurrences of a series in guild_scheduled_event_exceptions. The
        # exception ID is a snowflake made from the occurrence's original start time.
        for item in data.get('guild_scheduled_event_exceptions') or ():
            exceptions.append(SeriesException(original=snowflake_time(item['event_exception_id']),
                                              start=_instant(item.get('scheduled_start_time')),
                                              end=_instant(item.get('scheduled_end_time')),
                                              canceled=bool(item.get('is_canceled'))))
        return cls(id=int(data['id']), creator_id=int(creator) if creator else None,
                   name=data.get('name', ''), description=data.get('description') or '',
                   start=_instant(data.get('scheduled_start_time')),
                   end=_instant(data.get('scheduled_end_time')),
                   location=metadata.get('location') or '', status=int(data.get('status', STATUS_SCHEDULED)),
                   recurrence=data.get('recurrence_rule') or None, exceptions=tuple(exceptions),
                   image=data.get('image') or None)


# ---------------------------------------------------------------- recurring Discord events

DISCORD_EPOCH_MS = 1420070400000
FREQUENCY_YEARLY, FREQUENCY_MONTHLY, FREQUENCY_WEEKLY, FREQUENCY_DAILY = 0, 1, 2, 3
MAX_OCCURRENCES = 500


def snowflake_time(snowflake):
    return datetime.fromtimestamp(((int(snowflake) >> 22) + DISCORD_EPOCH_MS) / 1000, timezone.utc)


def time_snowflake(moment):
    return (int(moment.timestamp() * 1000) - DISCORD_EPOCH_MS) << 22


@dataclass(frozen=True)
class Occurrence:
    """One dated instance of a Discord event: the event itself, or one date of a series."""

    event: DiscordEvent
    start: datetime
    end: datetime

    @property
    def key(self):
        return (self.event.id, self.start)

    @property
    def series(self):
        return bool(self.event.recurrence)


def _nth_weekday(year, month, n, weekday):
    """The nth (1-5, or -1 for last) weekday (Monday=0) of a month, or None."""
    if n < 0:
        last = (date(year + month // 12, month % 12 + 1, 1) - timedelta(days=1))
        return last - timedelta(days=(last.weekday() - weekday) % 7)
    first = date(year, month, 1)
    day = first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (n - 1))
    return day if day.month == month else None


def _month_day(year, month, day):
    try:
        return date(year, month, day)
    except ValueError:
        return None


def _series_dates(rule, first):
    """Yield candidate dates for a Discord recurrence_rule, in order, starting from `first`."""
    frequency = int(rule.get('frequency', FREQUENCY_MONTHLY))
    interval = max(1, int(rule.get('interval') or 1))
    if frequency == FREQUENCY_DAILY:
        day = first
        while True:
            yield day
            day += timedelta(days=interval)
    elif frequency == FREQUENCY_WEEKLY:
        weekdays = sorted(rule.get('by_weekday') or [first.weekday()])
        week = first - timedelta(days=first.weekday())
        while True:
            for weekday in weekdays:
                yield week + timedelta(days=weekday)
            week += timedelta(weeks=interval)
    elif frequency == FREQUENCY_MONTHLY:
        year, month = first.year, first.month
        while True:
            days = [_nth_weekday(year, month, int(n['n']), int(n['day'])) for n in rule.get('by_n_weekday') or ()]
            days += [_month_day(year, month, int(d)) for d in rule.get('by_month_day') or ()]
            if not rule.get('by_n_weekday') and not rule.get('by_month_day'):
                days.append(_month_day(year, month, first.day))
            yield from sorted(d for d in days if d)
            month += interval
            year, month = year + (month - 1) // 12, (month - 1) % 12 + 1
    elif frequency == FREQUENCY_YEARLY:
        months = rule.get('by_month') or [first.month]
        month_days = rule.get('by_month_day') or [first.day]
        year = first.year
        while True:
            yield from sorted(d for d in (_month_day(year, int(m), int(md)) for m in months for md in month_days) if d)
            year += interval
    else:
        yield first


def occurrences(event, *, tz, until):
    """Occurrences of a Discord event that start no later than `until`, after series exceptions.

    Series repeat at the same local wall-clock time in `tz`, so an evening event stays in the
    evening across DST changes.
    """
    if event.start is None:
        return []
    length = event.end - event.start if event.end and event.end > event.start else DEFAULT_DURATION
    rule = event.recurrence
    if not rule:
        return [Occurrence(event, event.start, event.start + length)]
    first = (_instant(rule.get('start')) or event.start).astimezone(tz)
    rule_end = _instant(rule.get('end'))
    count = rule.get('count')
    changed = {exception.original: exception for exception in event.exceptions}
    found, produced = [], 0
    for day in _series_dates(rule, first.date()):
        if day < first.date():
            continue
        start = datetime.combine(day, first.time(), tz).astimezone(timezone.utc)
        if start > until or (rule_end and start > rule_end) or produced >= MAX_OCCURRENCES:
            break
        if count is not None and produced >= int(count):
            break
        produced += 1
        exception = changed.get(start)
        if exception and exception.canceled:
            continue
        new_start = (exception.start if exception and exception.start else start)
        new_end = (exception.end if exception and exception.end else new_start + length)
        found.append(Occurrence(event, new_start, new_end))
    return found


# ---------------------------------------------------------------- matching human-made events

# Thresholds for matching a Meetup event to a Discord event someone created by hand.
MATCH_WINDOW = timedelta(minutes=60)       # same local date and start within this → time matches
NEAR_MISS_WINDOW = timedelta(hours=24)     # a strong title this close but outside MATCH_WINDOW → REVIEW
MATCH_SCORE = 0.75                         # title similarity at or above this (with a time match) → MATCHED
REVIEW_SCORE = 0.40                        # at or above this but below MATCH_SCORE (time matches) → REVIEW
AMBIGUITY_MARGIN = 0.10                    # two strong candidates closer than this → REVIEW
STOPWORDS = frozenset('a an and at for in of on or the to with'.split())


def title_words(title):
    text = (title or '').casefold().replace('&', ' and ').replace('+', ' and ')
    text = re.sub(r"['’`]", '', text)
    return re.findall(r'[^\W_]+', text)


def normalize_title(title):
    """Case, punctuation, spacing and '&' vs 'and' folded away."""
    return ' '.join(title_words(title))


def title_similarity(a, b):
    """0..1: the average of containment (shared words / the shorter title) and overlap (Jaccard).

    Stop words are ignored unless a title has nothing else. "Using the Fiber Laser" vs "Using the
    Fiber Laser & Vinyl Cutter" is (3/3 + 3/5) / 2 = 0.80.
    """
    if normalize_title(a) == normalize_title(b):
        return 1.0 if normalize_title(a) else 0.0
    words_a, words_b = title_words(a), title_words(b)
    left = set(w for w in words_a if w not in STOPWORDS) or set(words_a)
    right = set(w for w in words_b if w not in STOPWORDS) or set(words_b)
    if not left or not right:
        return 0.0
    shared = len(left & right)
    return round((shared / min(len(left), len(right)) + shared / len(left | right)) / 2, 4)


def price_text(description):
    """The first line of a description that states a price ("$…" or "Free…"), unformatted."""
    for line in (description or '').splitlines():
        line = ' '.join(line.replace('*', ' ').split())
        if line and ('$' in line or re.search(r'\bfree\b', line, re.IGNORECASE)):
            return line
    return ''


def _signed_minutes(delta):
    minutes = round(delta.total_seconds() / 60)
    if minutes == 0:
        return 'same start time'
    return f'Discord starts {abs(minutes)} min {"later" if minutes > 0 else "earlier"}'


@dataclass(frozen=True)
class MatchInfo:
    """A Discord event (or one occurrence of a series) compared with a Meetup event."""

    discord_event_id: int
    discord_name: str
    start: datetime
    end: datetime
    confidence: float
    reason: str
    series: bool = False
    differences: tuple = ()    # (field, Discord value, Meetup value)


def _differences_from_meetup(item, occurrence):
    event = occurrence.event
    found = []
    if occurrence.start != item.start.astimezone(timezone.utc):
        found.append(('start', occurrence.start, item.start.astimezone(timezone.utc)))
    if ' '.join(event.name.split()) != item.name:
        found.append(('title', event.name, item.name))
    theirs, ours = price_text(event.description), price_text(item.description)
    if ours and theirs and theirs.casefold() != ours.casefold():  # no Discord price is unknown, not different
        found.append(('price', theirs, ours))
    return tuple(found)


def _match_info(item, occurrence, score, reason):
    return MatchInfo(occurrence.event.id, occurrence.event.name, occurrence.start, occurrence.end, score, reason,
                     occurrence.series, _differences_from_meetup(item, occurrence))


def match_human_event(item, candidates, *, tz, claimed=()):
    """Decide MATCHED / REVIEW / CREATE for one Meetup event against human-made Discord occurrences.

    Returns (action, [MatchInfo]). candidates: Occurrences of events the bot did not create.
    """
    for occurrence in candidates:
        if marker_uid(occurrence.event.description) == item.uid:
            return MATCHED, [_match_info(item, occurrence, 1.0, 'carries this event\'s Meetup sync ID')]
    start = item.start.astimezone(timezone.utc)
    day = item.start.astimezone(tz).date()
    scored = []
    for occurrence in candidates:
        delta = occurrence.start - start
        if abs(delta) > NEAR_MISS_WINDOW:
            continue
        score = title_similarity(item.name, occurrence.event.name)
        in_window = abs(delta) <= MATCH_WINDOW and occurrence.start.astimezone(tz).date() == day
        scored.append((score, in_window, delta, occurrence))
    scored.sort(key=lambda s: (-s[0], abs(s[2]), s[3].event.id))

    def explain(score, delta, occurrence, note=''):
        words = 'same title' if score == 1.0 else f'title similarity {score:.2f}'
        parts = [words, _signed_minutes(delta)]
        if occurrence.series:
            parts.append('occurrence of a recurring Discord series')
        if note:
            parts.append(note)
        return '; '.join(parts)

    strong = [s for s in scored if s[1] and s[0] >= MATCH_SCORE]
    if len(strong) >= 2 and strong[0][0] - strong[1][0] < AMBIGUITY_MARGIN:
        return REVIEW, [_match_info(item, o, sc, explain(sc, d, o, 'ambiguous: several Discord events fit'))
                        for sc, _, d, o in strong]
    if strong:
        score, _, delta, occurrence = strong[0]
        if occurrence.key in claimed:
            return REVIEW, [_match_info(item, occurrence, score, explain(
                score, delta, occurrence, f'already matched to {claimed[occurrence.key]!r}'))]
        return MATCHED, [_match_info(item, occurrence, score, explain(score, delta, occurrence))]
    weak = [s for s in scored if s[1] and REVIEW_SCORE <= s[0]]
    near = [s for s in scored if not s[1] and s[0] >= MATCH_SCORE]
    if weak or near:
        found = [_match_info(item, o, sc, explain(sc, d, o, 'title only partly similar')) for sc, _, d, o in weak]
        found += [_match_info(item, o, sc, explain(sc, d, o, 'similar title outside the match window'))
                  for sc, _, d, o in near]
        return REVIEW, found
    return CREATE, []


# ---------------------------------------------------------------- sync plan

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
    matches: tuple = ()        # MatchInfo for MATCHED and REVIEW
    cover: str = ''            # Meetup image URL to upload as the Discord cover, if any
    cover_note: str = ''       # why no cover is sent (or a caveat about the one that is)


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


def human_occurrences(existing, *, bot_user_id, tz, until):
    """Scheduled or live occurrences of Discord events the bot did not create."""
    found = []
    for event in existing:
        if event.creator_id != bot_user_id and event.status in (STATUS_SCHEDULED, STATUS_ACTIVE):
            found += occurrences(event, tz=tz, until=until)
    return sorted(found, key=lambda o: (o.start, o.event.id))


def plan_cover(item, target=None, *, covers=None, enabled=True, hand_made=False):
    """(cover URL to send or '', note) for one Meetup event and its Discord event (None: not created yet).

    covers: {discord_event_id: image URL the sync last applied}. A bot event is re-sent a cover only
    when the Meetup image changed. A hand-made event gets one only if it has no cover and is not a
    recurring series; its own cover is never replaced. A missing image never removes a cover.
    """
    if not enabled:
        return '', 'cover images are off (meetup_sync_cover_images)'
    if not item.image:
        if item.image_error:
            return '', f'no image: page {item.image_error}'
        return '', 'no image on the Meetup page'
    if not cover_image_url(item.image):
        return '', f'refused: {item.image} is not on meetupstatic.com'
    if target is None:
        return item.image, ''
    if hand_made:
        if target.recurrence:
            return '', 'hand-made recurring series; its cover is left alone'
        if target.image:
            return '', 'hand-made event already has a cover; left alone'
        return item.image, 'hand-made event has no cover; only the cover is added'
    if (covers or {}).get(target.id) == item.image:
        return '', 'unchanged since last applied'
    return item.image, ''


def plan_sync(feed, existing, *, bot_user_id, now, uid_map=None, default_location='', tz=None, covers=None,
              cover_images=True):
    """Compare the feed to Discord's scheduled events and return a list of PlanItems.

    existing: DiscordEvents for the guild. uid_map: {discord_event_id: uid} from SQLite.
    covers: {discord_event_id: cover image URL last applied} from SQLite.
    Only events created by bot_user_id are ever updated or cancelled. Before a CREATE, the
    Meetup event is matched against events people made by hand (MATCHED or REVIEW, never changed
    except to add a cover to one that has none; see plan_cover).
    """
    uid_map = uid_map or {}
    by_id = {event.id: event for event in existing}
    tz = tz or zone(DEFAULT_TIMEZONE) or timezone.utc
    now = now.astimezone(timezone.utc)
    plan = []
    owned = {}
    readable = [e.start for e in feed.events if not e.error]
    until = (max(readable).astimezone(timezone.utc) if readable else now) + NEAR_MISS_WINDOW
    human = human_occurrences(existing, bot_user_id=bot_user_id, tz=tz, until=until)
    claimed = {}
    marked = []
    for event in sorted(existing, key=lambda e: e.id):
        if event.creator_id != bot_user_id:
            if marker_uid(event.description):
                marked.append(event)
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
        if current is not None and item.venue_error and not (item.location or item.venue) and current.location:
            payload['location'] = current.location  # Don't flip an off-site venue to the default on a failed fetch.
        if current is None:
            action, matches = match_human_event(item, human, tz=tz, claimed=claimed)
            if action == MATCHED:
                match = matches[0]
                claimed[(match.discord_event_id, match.start)] = item.name
                cover, note = plan_cover(item, by_id[match.discord_event_id], covers=covers,
                                         enabled=cover_images, hand_made=True)
                plan.append(PlanItem(MATCHED, payload['name'], item.uid, match.discord_event_id, start=item.start,
                                     reason=match.reason, matches=tuple(matches), cover=cover, cover_note=note))
            else:
                cover, note = plan_cover(item, enabled=cover_images)
                plan.append(PlanItem(action, payload['name'], item.uid, payload=payload, start=item.start,
                                     matches=tuple(matches), cover=cover, cover_note=note))
            continue
        changes = _differences(payload, current)
        cover, note = plan_cover(item, current, covers=covers, enabled=cover_images)
        if cover:
            changes += (('image', (covers or {}).get(current_id), cover),)
        if changes:
            plan.append(PlanItem(UPDATE, payload['name'], item.uid, current_id, payload, changes, start=item.start,
                                 cover=cover, cover_note=note))
        else:
            plan.append(PlanItem(SKIP, payload['name'], item.uid, current_id, reason='up to date', start=item.start,
                                 cover_note=note))

    matched_ids = {m.discord_event_id for p in plan if p.action == MATCHED for m in p.matches}
    for event in marked:
        if event.id not in matched_ids:
            plan.append(PlanItem(SKIP, event.name, marker_uid(event.description), event.id,
                                 reason='has a Meetup marker but was not created by the bot; left alone',
                                 start=event.start))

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
    order = {action: index for index, action in enumerate(ACTIONS)}
    far = datetime.max.replace(tzinfo=timezone.utc)
    return sorted(plan, key=lambda p: (order[p.action], p.start or far, p.name))


# ---------------------------------------------------------------- gap report

@dataclass(frozen=True)
class FacebookEvent:
    """An event as listed on the guild's Facebook page (no API, so a hand-made fixture)."""

    name: str
    start: datetime
    end: datetime
    location: str = ''
    note: str = ''


def load_facebook(path, *, default_timezone=DEFAULT_TIMEZONE):
    """Read {"timezone": …, "events": [{"name", "start", "end"?, "location"?, "note"?}]}.

    Times without an offset are local to the fixture's timezone.
    """
    data = json.loads(Path(path).read_text(encoding='utf-8'))
    tz = zone(data.get('timezone') or default_timezone) if isinstance(data, dict) else zone(default_timezone)
    items = data.get('events', []) if isinstance(data, dict) else data
    if not isinstance(items, list):
        raise ValueError('The Facebook fixture must list events.')
    events = []
    for item in items:
        start = datetime.fromisoformat(item['start'])
        start = start if start.tzinfo else start.replace(tzinfo=tz)
        end = datetime.fromisoformat(item['end']) if item.get('end') else start + DEFAULT_DURATION
        end = end if end.tzinfo else end.replace(tzinfo=tz)
        events.append(FacebookEvent(' '.join(item['name'].split()), start.astimezone(timezone.utc),
                                    end.astimezone(timezone.utc), item.get('location', ''), item.get('note', '')))
    return sorted(events, key=lambda e: e.start)


SOURCES = ('Meetup', 'Discord', 'Facebook')


@dataclass(frozen=True)
class Listing:
    """One list's entry for an event: its title, start and a short pointer."""

    name: str
    start: datetime
    detail: str = ''


@dataclass
class ReportRow:
    listings: dict                     # source → Listing
    missing: dict = field(default_factory=dict)   # source → 'missing' or 'beyond feed horizon' / 'beyond list'
    notes: list = field(default_factory=list)

    @property
    def start(self):
        return min(listing.start for listing in self.listings.values())

    @property
    def name(self):
        for source in SOURCES:
            if source in self.listings:
                return self.listings[source].name
        return ''


@dataclass
class GapReport:
    horizon_end: datetime | None               # end of the last day the Meetup feed covers
    facebook_end: datetime | None
    on_meetup_only: list                       # CREATE PlanItems
    needs_review: list                         # REVIEW PlanItems
    in_discord_only: list                      # Occurrences within the feed horizon
    beyond_horizon: list                       # Occurrences after it
    continuing_series: list                    # next Occurrence of each series after the report's end
    matched: list                              # MATCHED PlanItems
    rows: list                                 # ReportRow, three-way
    conflicts: list                            # ReportRow with a time conflict
    facebook: bool = False


def _day_end(moment, tz):
    return datetime.combine(moment.astimezone(tz).date() + timedelta(days=1), time(), tz).astimezone(timezone.utc)


def _fits(name, start, listing, tz):
    """Title similarity if the two share a local date and start within MATCH_WINDOW, else None."""
    if abs(listing.start - start) > MATCH_WINDOW or listing.start.astimezone(tz).date() != start.astimezone(tz).date():
        return None
    return title_similarity(name, listing.name)


def gap_report(plan, feed, existing, *, bot_user_id, now, tz, facebook=None):
    """What each list (Meetup, Discord and optionally Facebook) has that the others lack."""
    now = now.astimezone(timezone.utc)
    readable = [e for e in feed.events if not e.error]
    horizon_end = _day_end(max(e.start for e in readable), tz) if readable else None
    upcoming_facebook = [e for e in facebook or () if e.start > now]
    facebook_end = _day_end(max(e.start for e in facebook), tz) if facebook else None
    report_end = max([moment for moment in (horizon_end, facebook_end) if moment] or [now])

    human = [o for o in human_occurrences(existing, bot_user_id=bot_user_id, tz=tz, until=report_end)
             if o.start > now]
    claimed = {(m.discord_event_id, m.start) for p in plan if p.action == MATCHED for m in p.matches}
    reviewed = {(m.discord_event_id, m.start) for p in plan if p.action == REVIEW for m in p.matches}
    unclaimed = [o for o in human if o.key not in claimed]
    in_horizon = [o for o in unclaimed if horizon_end and o.start < horizon_end]
    beyond = [o for o in unclaimed if not horizon_end or o.start >= horizon_end]
    continuing = []
    for event in existing:
        if event.recurrence and event.creator_id != bot_user_id and event.status in (STATUS_SCHEDULED, STATUS_ACTIVE):
            later = [o for o in occurrences(event, tz=tz, until=report_end + timedelta(days=400))
                     if o.start >= report_end]
            if later:
                continuing.append(later[0])

    feed_by_uid = {e.uid: e for e in readable}
    existing_by_id = {e.id: e for e in existing}
    rows = []
    for item in plan:
        meetup = feed_by_uid.get(item.uid)
        if meetup is None or meetup.start <= now or meetup.status == 'CANCELLED':
            continue
        if item.action not in (CREATE, UPDATE, MATCHED, REVIEW, SKIP) or (item.action == SKIP and
                                                                          item.reason != 'up to date'):
            continue
        listings = {'Meetup': Listing(meetup.name, meetup.start.astimezone(timezone.utc), meetup.url)}
        if item.action == MATCHED:
            match = item.matches[0]
            series = ', recurring series' if match.series else ''
            listings['Discord'] = Listing(match.discord_name, match.start,
                                          f'event {match.discord_event_id}, made by hand{series}')
        elif item.discord_event_id in existing_by_id:
            event = existing_by_id[item.discord_event_id]
            listings['Discord'] = Listing(event.name, event.start, f'event {event.id}, synced by the bot')
        row = ReportRow(listings)
        if item.action == REVIEW:
            row.notes.append('possible Discord match needs review: ' + '; '.join(
                f'{m.discord_name!r} {_clock(m.start, tz)}' for m in item.matches))
        rows.append(row)
    for occurrence in unclaimed:
        detail = f'event {occurrence.event.id}' + (', recurring series' if occurrence.series else '')
        if occurrence.key in reviewed:
            detail += ', under REVIEW'
        rows.append(ReportRow({'Discord': Listing(occurrence.event.name, occurrence.start, detail)}))

    for event in upcoming_facebook:
        best = None
        for row in rows:
            if 'Facebook' in row.listings:
                continue
            scores = [s for s in (_fits(event.name, event.start, listing, tz) for listing in row.listings.values())
                      if s is not None]
            if scores and max(scores) >= MATCH_SCORE and (best is None or max(scores) > best[0]):
                best = (max(scores), row)
        listing = Listing(event.name, event.start, event.note)
        if best:
            best[1].listings['Facebook'] = listing
        else:
            rows.append(ReportRow({'Facebook': listing}))

    rows.sort(key=lambda r: (r.start, r.name))
    conflicts = []
    for row in rows:
        ends = {'Meetup': horizon_end, 'Discord': None, 'Facebook': facebook_end}
        for source in SOURCES if facebook is not None else SOURCES[:2]:
            if source in row.listings:
                continue
            end = ends[source]
            if end and row.start >= end:
                row.missing[source] = 'beyond feed horizon' if source == 'Meetup' else 'beyond list'
            else:
                row.missing[source] = 'missing'
        times = {source: listing.start for source, listing in row.listings.items()}
        if len(set(times.values())) > 1:
            row.notes.append('time conflict: ' + ', '.join(f'{source} {_clock(start, tz)}'
                                                           for source, start in times.items())
                             + ' — check with the organizer')
            conflicts.append(row)
        titles = {source: listing.name for source, listing in row.listings.items()}
        if len({normalize_title(name) for name in titles.values()}) > 1:
            row.notes.append('titles differ: ' + '; '.join(f'{source} {name!r}' for source, name in titles.items()))
    return GapReport(horizon_end, facebook_end,
                     [p for p in plan if p.action == CREATE], [p for p in plan if p.action == REVIEW],
                     in_horizon, beyond, continuing, [p for p in plan if p.action == MATCHED], rows, conflicts,
                     facebook is not None)


def _clock(moment, tz):
    return moment.astimezone(tz).strftime('%-I:%M %p')


def _day(moment, tz):
    return moment.astimezone(tz).strftime('%a %b %-d %Y')


def _day_clock(moment, tz):
    return f'{_day(moment, tz):<15} {_clock(moment, tz):>8}'


def _series_text(rule):
    names = {FREQUENCY_YEARLY: 'yearly', FREQUENCY_MONTHLY: 'monthly', FREQUENCY_WEEKLY: 'weekly',
             FREQUENCY_DAILY: 'daily'}
    text = names.get(int(rule.get('frequency', -1)), 'repeating')
    ordinal = {1: 'first', 2: 'second', 3: 'third', 4: 'fourth', 5: 'fifth', -1: 'last'}
    weekday = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday']
    for n in rule.get('by_n_weekday') or ():
        text += f' on the {ordinal.get(int(n["n"]), n["n"])} {weekday[int(n["day"])]}'
    return text


def render_gaps(report, *, tz):
    lines = ['', '=' * 78, 'GAP REPORT', '=' * 78]
    if report.horizon_end:
        last = report.horizon_end - timedelta(days=1)
        lines.append(f'Meetup feed horizon: through {_day(last, tz)} (the feed lists only about the next 10 '
                     'events; later dates are "beyond feed horizon", not missing).')
    if report.facebook and report.facebook_end:
        lines.append(f'Facebook list (manual fixture): through {_day(report.facebook_end - timedelta(days=1), tz)}.')

    lines += ['', f'On Meetup, missing from Discord ({len(report.on_meetup_only)}; the sync would CREATE these)']
    for item in report.on_meetup_only:
        lines.append(f'  {_day_clock(item.start, tz)}  {item.name}')
    if report.needs_review:
        lines += ['', f'Needs review before creating ({len(report.needs_review)})']
        for item in report.needs_review:
            lines.append(f'  {_day_clock(item.start, tz)}  {item.name}')
            for match in item.matches:
                lines.append(f'      ? {match.discord_name!r} {_day(match.start, tz)} {_clock(match.start, tz)}, '
                             f'confidence {match.confidence:.2f}: {match.reason}')

    lines += ['', f'In Discord, missing from Meetup ({len(report.in_discord_only)}; for whoever posts to Meetup)']
    for occurrence in report.in_discord_only:
        series = '  [recurring series]' if occurrence.series else ''
        lines.append(f'  {_day_clock(occurrence.start, tz)}  '
                     f'{occurrence.event.name}{series}')
    if not report.in_discord_only:
        lines.append('  (none)')
    lines += ['', f'In Discord, beyond feed horizon ({len(report.beyond_horizon)}; not missing, the feed '
                  'does not reach these dates yet)']
    for occurrence in report.beyond_horizon:
        series = '  [recurring series]' if occurrence.series else ''
        lines.append(f'  {_day_clock(occurrence.start, tz)}  '
                     f'{occurrence.event.name}{series}')
    for occurrence in report.continuing_series:
        lines.append(f'  … {occurrence.event.name}: {_series_text(occurrence.event.recurrence)}; '
                     f'continues, next {_day(occurrence.start, tz)} {_clock(occurrence.start, tz)}')

    lines += ['', f'Matched ({len(report.matched)}; made by hand in Discord, never changed by the sync)']
    for item in report.matched:
        match = item.matches[0]
        lines.append(f'  {_day_clock(item.start, tz)}  {item.name}  ↔  '
                     f'{match.discord_name!r} (confidence {match.confidence:.2f})')
        for key, theirs, ours in match.differences:
            if key == 'start':
                lines.append(f'      time:  Discord {_clock(theirs, tz)}, Meetup {_clock(ours, tz)}')
            else:
                lines.append(f'      {key}: Discord {theirs!r}, Meetup {ours!r}')
        if not match.differences:
            lines.append('      no differences in time, title or price')

    columns = SOURCES if report.facebook else SOURCES[:2]
    title = ' / '.join(columns)
    lines += ['', f'Side by side ({title}; times are {tz.key if hasattr(tz, "key") else tz})',
              f'  {"Date":<16} {"Event":<46} ' + ' '.join(f'{c:<10}' for c in columns)]
    for row in report.rows:
        cells = []
        for source in columns:
            if source in row.listings:
                cells.append(f'{_clock(row.listings[source].start, tz):<10}')
            else:
                cells.append(f'{"(beyond)" if row.missing.get(source, "").startswith("beyond") else "MISSING":<10}')
        name = row.name if len(row.name) <= 46 else row.name[:45] + '…'
        lines.append(f'  {_day(row.start, tz):<16} {name:<46} ' + ' '.join(cells).rstrip())
        for note in row.notes:
            lines.append(f'      {note}')
    lines.append('  (beyond) = after the last date that list covers, so absence there is expected.')

    lines += ['', f'Check with the organizer ({len(report.conflicts)} time conflicts)']
    for row in report.conflicts:
        times = ', '.join(f'{source} {_clock(listing.start, tz)}' for source, listing in row.listings.items())
        lines.append(f'  {_day(row.start, tz):<15}  {row.name}: {times}')
    if not report.conflicts:
        lines.append('  (none)')
    return '\n'.join(line.rstrip() for line in lines) + '\n'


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
                CREATE TABLE IF NOT EXISTS meetup_event_covers (
                    guild_id INTEGER NOT NULL,
                    discord_event_id INTEGER NOT NULL,
                    image_url TEXT NOT NULL,
                    PRIMARY KEY (guild_id, discord_event_id)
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
            database.execute('DELETE FROM meetup_event_covers WHERE guild_id = ? AND discord_event_id = ?',
                             (guild_id, discord_event_id))

    def record_cover(self, guild_id, discord_event_id, image_url):
        """Remember the Meetup image URL uploaded as this event's cover, so it is not sent again."""
        with closing(sqlite3.connect(self.path)) as database, database:
            database.execute('''
                INSERT INTO meetup_event_covers (guild_id, discord_event_id, image_url) VALUES (?, ?, ?)
                ON CONFLICT (guild_id, discord_event_id) DO UPDATE SET image_url = excluded.image_url
            ''', (guild_id, discord_event_id, image_url))

    def covers(self, guild_id):
        with closing(sqlite3.connect(self.path)) as database:
            return dict(database.execute('''
                SELECT discord_event_id, image_url FROM meetup_event_covers WHERE guild_id = ?
            ''', (guild_id,)).fetchall())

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
    fetch_venues: bool = True
    cover_images: bool = True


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
    flags = {}
    for option in ('meetup_fetch_venues', 'meetup_sync_cover_images'):
        value = configuration.get(option)
        if value is None:
            value = True
        if not isinstance(value, bool):
            raise ValueError(f'{option} must be true or false.')
        flags[option] = value
    return MeetupSettings(enabled=configuration.get('meetup_sync_enabled') is True, ical_url=url.strip(),
                          announce_channel_id=int(channel) if channel else None,
                          interval_minutes=interval, default_location=' '.join(location.split()),
                          fetch_venues=flags['meetup_fetch_venues'],
                          cover_images=flags['meetup_sync_cover_images'])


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


# ---------------------------------------------------------------- venues from event pages

MEETUP_HOST = 'www.meetup.com'
USER_AGENT = 'CFMG-Discord-Bot/1.0 (Meetup venue lookup)'
MAX_PAGE_BYTES = 2 * 1024 * 1024
MAX_REDIRECTS = 3
VENUE_TTL = timedelta(hours=12)          # A venue found (or a page with none) is reused this long.
VENUE_FAILURE_TTL = timedelta(minutes=30)  # A failed fetch is retried after this.
_LD_JSON = re.compile(r'<script\b[^>]*\btype\s*=\s*["\']application/ld\+json["\'][^>]*>(.*?)</script\s*>',
                      re.IGNORECASE | re.DOTALL)


class VenueError(ValueError):
    """An event page could not be fetched or was refused."""


def meetup_page_url(url):
    """True for https://www.meetup.com/... URLs, the only pages the venue lookup will fetch."""
    try:
        parts = urlsplit(url or '')
        port = parts.port
    except ValueError:
        return False
    return (parts.scheme == 'https' and parts.hostname == MEETUP_HOST and port is None
            and parts.username is None and parts.password is None)


def _ld_objects(page):
    for match in _LD_JSON.finditer(page):
        try:
            data = json.loads(match.group(1).strip())
        except ValueError:
            continue
        pending = [data]
        while pending:
            item = pending.pop(0)
            if isinstance(item, list):
                pending[:0] = item
            elif isinstance(item, dict):
                yield item
                if '@graph' in item:
                    pending.insert(0, item['@graph'])


def _types(item):
    kind = item.get('@type')
    kinds = kind if isinstance(kind, list) else [kind]
    return {k for k in kinds if isinstance(k, str)}


def _clean(value):
    return ' '.join(html_unescape(value).split()) if isinstance(value, str) else ''


def _place_text(place):
    if isinstance(place, str):
        return _clean(place)
    name = _clean(place.get('name'))
    address = place.get('address')
    if isinstance(address, dict):
        street = _clean(address.get('streetAddress')) or ', '.join(
            part for part in (_clean(address.get('addressLocality')), _clean(address.get('addressRegion'))) if part)
    else:
        street = _clean(address)
    if name and street:
        if name.casefold() in street.casefold():
            return street
        if street.casefold() in name.casefold():
            return name
    return ', '.join(part for part in (name, street) if part)


def _page_events(page, url):
    """JSON-LD Event objects on a page, the one whose url is `url` first."""
    if isinstance(page, bytes):
        page = page.decode('utf-8', 'replace')
    events = [o for o in _ld_objects(page) if any(t == 'Event' or t.endswith('Event') for t in _types(o))]
    events.sort(key=lambda o: 0 if url and o.get('url') == url else 1)
    return events


def venue_from_page(page, *, url=''):
    """The location text in an event page's JSON-LD Event, or '' if the page names none.

    A Place becomes 'Name, street address' (the name is dropped when the street already
    contains it). An online-only event becomes 'Online event: <event URL>'. A hybrid event
    with a Place gets ' (also online)'.
    """
    return _venue(_page_events(page, url), url)


def _venue(events, url):
    for event in events:
        mode = event.get('eventAttendanceMode')
        mode = mode if isinstance(mode, str) else ''
        locations = event.get('location')
        locations = locations if isinstance(locations, list) else [locations]
        places, virtual = [], mode.endswith('OnlineEventAttendanceMode')
        for location in locations:
            if isinstance(location, dict) and 'VirtualLocation' in _types(location):
                virtual = True
            elif isinstance(location, (dict, str)) and _place_text(location):
                places.append(_place_text(location))
        if places and not mode.endswith('OnlineEventAttendanceMode'):
            hybrid = virtual or mode.endswith('MixedEventAttendanceMode')
            return places[0] + (' (also online)' if hybrid else '')
        if virtual:
            link = event.get('url') if meetup_page_url(event.get('url')) else url
            return f'Online event: {link}' if link else 'Online event'
    return ''


# ---------------------------------------------------------------- cover images from event pages

COVER_DOMAIN = 'meetupstatic.com'
MAX_IMAGE_BYTES = 8 * 1024 * 1024
IMAGE_TYPES = {'image/jpeg': (b'\xff\xd8\xff',), 'image/png': (b'\x89PNG\r\n\x1a\n',),
               'image/gif': (b'GIF87a', b'GIF89a'), 'image/webp': (b'RIFF',)}
# meetupstatic.com serves WebP for a .jpg URL to clients that accept it; ask for the file's own type.
COVER_ACCEPT = 'image/jpeg, image/png, image/gif;q=0.8'
COVER_ASPECT = 800 / 320    # Discord's recommended cover shape; only breaks ties between equal sizes.
_IMAGE_SIZE = re.compile(r'/(\d{1,5})x(\d{1,5})\.[A-Za-z]+$')


def cover_image_url(url):
    """True for https URLs on meetupstatic.com or its subdomains, the only cover images downloaded."""
    try:
        parts = urlsplit(url or '')
        port = parts.port
    except ValueError:
        return False
    host = (parts.hostname or '').lower()
    return (parts.scheme == 'https' and (host == COVER_DOMAIN or host.endswith('.' + COVER_DOMAIN))
            and port is None and parts.username is None and parts.password is None)


def _image_candidates(value):
    """(url, width, height) for a JSON-LD image: a URL, an ImageObject or a list of either."""
    items = value if isinstance(value, list) else [value]
    for item in items:
        width = height = 0
        if isinstance(item, dict):
            link = item.get('contentUrl') or item.get('url')
            try:
                width, height = int(item.get('width') or 0), int(item.get('height') or 0)
            except (TypeError, ValueError):
                width = height = 0
        else:
            link = item
        if not isinstance(link, str) or not link.strip():
            continue
        link = link.strip()
        if not (width and height):
            size = _IMAGE_SIZE.search(urlsplit(link).path)
            width, height = (int(size.group(1)), int(size.group(2))) if size else (0, 0)
        yield link, width, height


def best_image(value):
    """The image URL to use as a cover: the largest listed (by the WxH in Meetup's URLs or the
    ImageObject's width and height), preferring meetupstatic.com, then the shape nearest 800x320."""
    best, best_key = '', None
    for index, (link, width, height) in enumerate(_image_candidates(value)):
        aspect = width / height if width and height else 0
        key = (cover_image_url(link), width * height, -abs(aspect - COVER_ASPECT), -index)
        if best_key is None or key > best_key:
            best, best_key = link, key
    return best


def image_from_page(page, *, url=''):
    """The cover image URL from an event page's JSON-LD Event, or ''."""
    return _image(_page_events(page, url))


def _image(events):
    for event in events:
        image = best_image(event.get('image'))
        if image:
            return image
    return ''


def image_data_uri(data, content_type):
    """A base64 data URI for Discord's 'image' field. Raises VenueError for a refused image."""
    kind = (content_type or '').split(';', 1)[0].strip().lower()
    if kind not in IMAGE_TYPES:
        raise VenueError(f'refused: content type {kind or "(none)"} is not jpeg, png, gif or webp')
    if len(data) > MAX_IMAGE_BYTES:
        raise VenueError(f'refused: image is larger than {MAX_IMAGE_BYTES // (1024 * 1024)} MB')
    if not data.startswith(IMAGE_TYPES[kind]) or (kind == 'image/webp' and data[8:12] != b'WEBP'):
        raise VenueError(f'refused: the data is not a {kind.split("/")[1]} image')
    return f'data:{kind};base64,' + base64.b64encode(data).decode('ascii')


async def fetch_cover_image(session, url):
    """GET a cover image: (bytes, content type). Redirects are followed only within meetupstatic.com."""
    import aiohttp

    for _ in range(MAX_REDIRECTS + 1):
        if not cover_image_url(url):
            raise VenueError('refused: not a meetupstatic.com URL')
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=20, connect=5), allow_redirects=False,
                               headers={'User-Agent': USER_AGENT, 'Accept': COVER_ACCEPT}) as response:
            if response.status in (301, 302, 303, 307, 308) and response.headers.get('Location'):
                url = urljoin(url, response.headers['Location'])
                continue
            if response.status != 200:
                raise VenueError(f'HTTP {response.status}')
            content_type = response.headers.get('Content-Type', '')
            if content_type.split(';', 1)[0].strip().lower() not in IMAGE_TYPES:
                raise VenueError(f'refused: content type {content_type or "(none)"} is not jpeg, png, gif or webp')
            length = response.headers.get('Content-Length', '')
            if length.isdigit() and int(length) > MAX_IMAGE_BYTES:
                raise VenueError(f'refused: image is larger than {MAX_IMAGE_BYTES // (1024 * 1024)} MB')
            data = bytearray()
            async for chunk in response.content.iter_chunked(64 * 1024):
                data.extend(chunk)
                if len(data) > MAX_IMAGE_BYTES:
                    raise VenueError(f'refused: image is larger than {MAX_IMAGE_BYTES // (1024 * 1024)} MB')
            return bytes(data), content_type
    raise VenueError('too many redirects')


async def load_cover(url, *, fetch=None, session=None):
    """(data URI, '') for a cover image URL, or ('', reason). Never raises: a cover is optional.

    fetch is an async callable url -> (bytes, content type); by default fetch_cover_image with
    `session` (or a session of its own).
    """
    if not cover_image_url(url):
        return '', 'refused: not a meetupstatic.com URL'
    owned = None
    try:
        if fetch is None:
            import aiohttp

            if session is None:
                session = owned = aiohttp.ClientSession()
            fetch = lambda target: fetch_cover_image(session, target)  # noqa: E731
        data, content_type = await fetch(url)
        return image_data_uri(data, content_type), ''
    except Exception as error:  # A cover must never block creating or updating the event.
        reason = str(error) if isinstance(error, VenueError) else type(error).__name__
        LOG.warning('Meetup cover image not used for %s: %s', url, reason)
        return '', reason
    finally:
        if owned is not None:
            await owned.close()


async def cover_fields(item, fields, *, fetch=None, session=None):
    """Fields for create/edit with the item's cover added when it downloads: (fields, applied URL or None).

    On failure the fields go out without 'image', so the event is still created or updated, and
    the applied URL is None so the next sync tries again. Record the applied URL with
    MeetupEventMap.record_cover after Discord accepts the request.
    """
    if not item.cover:
        return dict(fields), None
    uri, _ = await load_cover(item.cover, fetch=fetch, session=session)
    if not uri:
        return dict(fields), None
    return {**fields, 'image': uri}, item.cover


async def fetch_event_page(session, url):
    """GET a Meetup event page. Redirects are followed only within www.meetup.com."""
    import aiohttp

    for _ in range(MAX_REDIRECTS + 1):
        if not meetup_page_url(url):
            raise VenueError('not a www.meetup.com URL')
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=15, connect=5), allow_redirects=False,
                               headers={'User-Agent': USER_AGENT, 'Accept': 'text/html'}) as response:
            if response.status in (301, 302, 303, 307, 308) and response.headers.get('Location'):
                url = urljoin(url, response.headers['Location'])
                continue
            if response.status != 200:
                raise VenueError(f'HTTP {response.status}')
            data = bytearray()
            async for chunk in response.content.iter_chunked(64 * 1024):
                data.extend(chunk)
                if len(data) > MAX_PAGE_BYTES:
                    raise VenueError('page is unexpectedly large')
            return bytes(data)
    raise VenueError('too many redirects')


def saved_pages(directory):
    """An offline fetcher for VenueLookup: <directory>/<last URL path segment>.html."""
    directory = Path(directory)

    async def fetch(url):
        name = urlsplit(url).path.rstrip('/').rsplit('/', 1)[-1]
        try:
            return (directory / f'{name}.html').read_bytes()
        except OSError as error:
            raise VenueError(f'no saved page {name}.html') from error

    return fetch


class VenueLookup:
    """Fills MeetupEvent.venue from each event's Meetup page, one fetch per URL per run at most.

    Keep one instance for the life of the bot: results are cached across runs (VENUE_TTL, or
    VENUE_FAILURE_TTL after a failure), and a failed fetch reuses the last venue found. fetch is
    an async callable url -> bytes; by default pages are fetched with aiohttp.
    """

    def __init__(self, fetch=None, *, ttl=VENUE_TTL, failure_ttl=VENUE_FAILURE_TTL, venues=True, images=True):
        self.fetch = fetch
        self.ttl, self.failure_ttl = ttl, failure_ttl
        self.venues, self.images = venues, images
        self.cache = {}  # url -> (expires, venue, image, error)
        self.stats = {}

    def _wanted(self, event, now):
        needed = (self.venues and not event.location) or self.images
        return (needed and not event.error and event.url and event.status != 'CANCELLED'
                and (now is None or event.end > now))

    async def apply(self, feed, *, now=None, session=None):
        """A copy of feed whose events carry the page's venue (without a LOCATION) and image, or venue_error."""
        now = now.astimezone(timezone.utc) if now else None
        clock = now or datetime.now(timezone.utc)
        wanted = [e for e in feed.events if self._wanted(e, now)]
        urls = {e.url for e in wanted}
        self.cache = {url: entry for url, entry in self.cache.items() if url in urls}
        self.stats = {'fetched': 0, 'cached': 0, 'failed': 0, 'refused': 0}
        results = {}
        fetch, owned_session = self.fetch, None
        try:
            for url in sorted(urls):
                if not meetup_page_url(url):
                    self.stats['refused'] += 1
                    results[url] = ('', '', 'refused: not a www.meetup.com URL')
                    continue
                cached = self.cache.get(url)
                if cached and cached[0] > clock:
                    self.stats['cached'] += 1
                    results[url] = cached[1:]
                    continue
                if fetch is None:
                    import aiohttp

                    if session is None:
                        session = owned_session = aiohttp.ClientSession()
                    fetch = lambda target: fetch_event_page(session, target)  # noqa: E731
                try:
                    events = _page_events(await fetch(url), url)
                    venue, image, problem = _venue(events, url), _image(events), ''
                    self.stats['fetched'] += 1
                    self.cache[url] = (clock + self.ttl, venue, image, '')
                except Exception as error:  # One bad page must not stop the sync.
                    reason = str(error) if isinstance(error, VenueError) else type(error).__name__
                    LOG.warning('Meetup venue lookup failed for %s: %s', url, reason)
                    self.stats['failed'] += 1
                    venue, image = (cached[1], cached[2]) if cached else ('', '')
                    problem = f'fetch failed: {reason}' + ('; using the last venue found' if venue else '')
                    self.cache[url] = (clock + self.failure_ttl, venue, image, problem)
                results[url] = (venue, image, problem)
        finally:
            if owned_session is not None:
                await owned_session.close()
        events = []
        for event in feed.events:
            if event.url in results and self._wanted(event, now):
                venue, image, error = results[event.url]
                if self.venues and not event.location:
                    event = replace(event, venue=venue, venue_error=error)
                if self.images:
                    event = replace(event, image=image, image_error=error)
            events.append(event)
        return Feed(name=feed.name, events=events)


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


def _where(event, location, default_location):
    note = f'from {location_source(event, default_location)}'
    if event.venue_error:
        note += f'; page {event.venue_error}'
    return f'{location}  ({note})'


def render_locations(feed_events, *, tz, now, default_location='', feed_name=''):
    """Each upcoming feed event's Discord location and where it came from; off-site venues flagged."""
    upcoming = sorted((e for e in feed_events if not e.error and e.status != 'CANCELLED' and e.end > now),
                      key=lambda e: (e.start, e.uid))
    lines = ['', 'Locations (upcoming feed events):']
    if not upcoming:
        lines.append('  (none)')
    offsite = 0
    for event in upcoming:
        location = discord_payload(event, calendar_name=feed_name, default_location=default_location)['location']
        away = bool(default_location) and location.casefold() != default_location.casefold()
        offsite += away
        lines.append(f'  {_day_clock(event.start, tz)}  {event.name}')
        lines.append(f'      {"NOT THE SHOP: " if away else ""}{_where(event, location, default_location)}')
    if default_location:
        lines.append(f'  {offsite} of {len(upcoming)} not at the default location ({default_location}).')
    return '\n'.join(line.rstrip() for line in lines) + '\n'


def _cover_line(item, checks):
    if item.cover:
        text = item.cover + (f'  ({item.cover_note})' if item.cover_note else '')
        if checks is not None:
            text += f'  [download: {checks.get(item.cover, "not checked")}]'
        return f'        Cover:    {text}'
    if item.cover_note:
        return f'        Cover:    none ({item.cover_note})'
    return None


def cover_summary(plan, feed_events, *, now, enabled=True):
    upcoming = [e for e in feed_events if not e.error and e.status != 'CANCELLED' and e.end > now]
    with_image = sum(1 for e in upcoming if e.image)
    if not enabled:
        return f'off (meetup_sync_cover_images); {with_image} of {len(upcoming)} upcoming events have a Meetup image'
    sending = sum(1 for item in plan if item.cover)
    return f'{with_image} of {len(upcoming)} upcoming events have a Meetup image; {sending} cover(s) would be sent'


async def check_covers(urls, *, fetch=None):
    """Download each cover the way the sync would: {url: 'ok, 123 KB image/jpeg' or the reason it is refused}."""
    results = {}
    for url in sorted(set(urls)):
        uri, problem = await load_cover(url, fetch=fetch)
        if uri:
            kind, data = uri[5:].split(';base64,', 1)
            results[url] = f'ok, {len(base64.b64decode(data)) // 1024} KB {kind}'
        else:
            results[url] = problem
    return results


def render_plan(plan, *, tz, feed_events, existing_count, source, now, settings=None, default_location='',
                venues='', covers='', cover_checks=None):
    events = {e.uid: e for e in feed_events}
    lines = ['Meetup → Discord scheduled events: sync plan (DRY RUN, nothing was changed)',
             f'Feed:     {source} ({len(feed_events)} events)',
             f'Discord:  {existing_count} existing scheduled events',
             f'Now:      {_show(now, tz)}']
    if venues:
        lines.append(f'Venues:   {venues}')
    if covers:
        lines.append(f'Covers:   {covers}')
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
            lines.append(f'        Where:    {_where(meetup, p["location"], default_location)}')
            lines.append(f'        Details:  {len(p["description"])}/{MAX_DESCRIPTION} chars, {meetup.url or "no URL"}')
        elif item.action == UPDATE:
            lines.append(f'        Discord event {item.discord_event_id}')
            for key, old, new in item.changes:
                lines.append(f'        {key}: {_show(old, tz)} → {_show(new, tz)}')
        elif item.action == CANCEL:
            lines.append(f'        Discord event {item.discord_event_id}, {_when(item.start, None, tz)}: {item.reason}')
        elif item.action == MATCHED:
            match = item.matches[0]
            lines.append(f'        Meetup:   {_when(item.start, None, tz)}')
            lines.append(f'        Discord:  {match.discord_name!r}, event {match.discord_event_id}, '
                         f'{_when(match.start, None, tz)}; made by hand, never changed by the sync')
            lines.append(f'        Match:    confidence {match.confidence:.2f}: {match.reason}')
            for key, theirs, ours in match.differences:
                lines.append(f'        Differs:  {key}: Discord {_show(theirs, tz)}, Meetup {_show(ours, tz)}')
        elif item.action == REVIEW:
            p = item.payload
            lines.append(f'        Meetup:   {_when(p["scheduled_start_time"], p["scheduled_end_time"], tz)}'
                         ' (not created until someone decides)')
            for match in item.matches:
                lines.append(f'        Maybe:    {match.discord_name!r}, event {match.discord_event_id}, '
                             f'{_when(match.start, None, tz)}, confidence {match.confidence:.2f}: {match.reason}')
        else:
            when = f'{_when(item.start, None, tz)}: ' if item.start else ''
            lines.append(f'        {when}{item.reason}')
        cover = _cover_line(item, cover_checks)
        if cover:
            lines.append(cover)
        lines.append(f'        UID: {item.uid or "(none)"}')
    counts = {action: sum(1 for item in plan if item.action == action) for action in ACTIONS}
    lines += ['', 'Summary: ' + ', '.join(f'{count} {action.lower()}' for action, count in counts.items())]
    return '\n'.join(line.rstrip() for line in lines) + '\n'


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
    parser.add_argument('--facebook', help='JSON fixture of Facebook page events, hand-copied (adds a column)')
    parser.add_argument('--now', help='Pretend the current time is this ISO 8601 timestamp')
    parser.add_argument('--timezone', default=DEFAULT_TIMEZONE, help='Time zone for display (default: %(default)s)')
    parser.add_argument('--venues', metavar='fetch|off|DIR',
                        help='Look up venues and cover images on Meetup event pages: fetch them, off, or read saved '
                             'pages <DIR>/<event id>.html. Default: fetch for the live feed (unless both '
                             'meetup_fetch_venues and meetup_sync_cover_images are false), off with --ics.')
    parser.add_argument('--check-covers', action='store_true',
                        help='Also download each cover image the plan would send and report its size and type '
                             '(fetches from meetupstatic.com).')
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

    pages = settings.fetch_venues or settings.cover_images
    venues = args.venues or ('fetch' if pages and not args.ics else 'off')
    if venues == 'off':
        venue_status = 'not looked up (feed LOCATION, then meetup_default_location)'
    else:
        options = dict(venues=settings.fetch_venues, images=settings.cover_images)
        if venues == 'fetch':
            lookup, where = VenueLookup(**options), 'fetched from www.meetup.com'
        elif Path(venues).is_dir():
            lookup, where = VenueLookup(saved_pages(venues), **options), f'saved pages in {venues}'
        else:
            parser.error(f'--venues: {venues!r} is not fetch, off or a directory')
        if not settings.fetch_venues:
            where += ', pages read for cover images only'
        feed = asyncio.run(lookup.apply(feed, now=now))
        venue_status = where + ' (' + ', '.join(f'{count} {key}' for key, count in lookup.stats.items()) + ')'

    bot_user_id, existing = (None, [])
    if args.existing:
        bot_user_id, existing = load_fixture(args.existing)
    bot_user_id = args.bot_user_id or bot_user_id or 0
    uid_map, applied_covers = {}, {}
    if args.map_db:
        with closing(sqlite3.connect(f'file:{args.map_db}?mode=ro', uri=True)) as database:
            uid_map = dict(database.execute('SELECT discord_event_id, uid FROM meetup_discord_events '
                                            'WHERE guild_id = ?', (args.guild_id,)).fetchall())
            try:
                applied_covers = dict(database.execute('SELECT discord_event_id, image_url FROM meetup_event_covers '
                                                       'WHERE guild_id = ?', (args.guild_id,)).fetchall())
            except sqlite3.OperationalError:
                applied_covers = {}  # A map made before cover images existed.

    facebook = load_facebook(args.facebook) if args.facebook else None

    plan = plan_sync(feed, existing, bot_user_id=bot_user_id, now=now, uid_map=uid_map,
                     default_location=settings.default_location, tz=tz, covers=applied_covers,
                     cover_images=settings.cover_images)
    covers = cover_summary(plan, feed.events, now=now, enabled=settings.cover_images)
    if venues == 'off' and settings.cover_images:
        covers = 'event pages not read, so no cover images'
    checks = asyncio.run(check_covers(item.cover for item in plan if item.cover)) if args.check_covers else None
    sys.stdout.write(render_plan(plan, tz=tz, feed_events=feed.events, existing_count=len(existing),
                                 source=source, now=now, settings=settings if args.options else None,
                                 default_location=settings.default_location, venues=venue_status,
                                 covers=covers, cover_checks=checks))
    sys.stdout.write(render_locations(feed.events, tz=tz, now=now, default_location=settings.default_location,
                                      feed_name=feed.name))
    report = gap_report(plan, feed, existing, bot_user_id=bot_user_id, now=now, tz=tz, facebook=facebook)
    sys.stdout.write(render_gaps(report, tz=tz))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
