# Meetup event sync (proof of concept)

`addons/cfmg_occupancy/meetup_events.py` reads the guild's public Meetup iCal feed and works out how Discord's scheduled events would change to match it. This is a dry-run proof of concept. The bot does not import the module yet, and nothing here calls Discord.

## How it works

1. **Fetch and parse.** The module downloads `meetup_ical_url` (1 MiB cap) and parses each `VEVENT`. The parser unfolds continuation lines as bytes before decoding, because Meetup folds lines at 75 octets and can split a UTF-8 character. It also unescapes `\n \, \; \\`. Times can be UTC (`Z`), `TZID` (IANA names, or Windows names mapped through the feed's `VTIMEZONE` `X-LIC-LOCATION`), floating or all-day (`VALUE=DATE`), with `DTEND`, `DURATION` or a default length. DST conversion uses `zoneinfo`. An entry it cannot read is reported as SKIP and does not stop the sync.
2. **Shape for Discord.** Each event becomes an **external** scheduled event (guild-only) with:
   - the name, cut to 100 characters;
   - the description, cut to 1000 characters, with Meetup's repeated group name removed, followed by the event URL and a final marker line, `Meetup sync ID: <iCal UID>`. The marker is never truncated;
   - the location (100 characters), taken from the first of: the feed's `LOCATION`, the venue on the event's Meetup page (see [Venues](#venues)), `meetup_default_location`, then the Meetup event URL. The current feed has no `LOCATION`.
3. **Match the bot's events.** The iCal `UID` is the key. Existing Discord events are matched first through the SQLite map at `/data/meetup_events.sqlite3` (`guild_id, uid → discord_event_id`) and then through the marker line. An event counts as the sync's own only if **the bot created it**. Events from other creators are never changed, even when they carry a marker.
4. **Match events people made by hand.** CFMG already posts events to Discord by hand. Before planning a CREATE, the sync compares the Meetup event with every scheduled or live Discord event the bot did not create:
   - A hand-made event that carries this event's marker is a match wherever it is.
   - Otherwise both **time** and **title** must fit. Time fits when the Discord start is on the same local date and within `MATCH_WINDOW` (60 minutes). Title similarity folds case, punctuation, spacing and `&`/`and`, drops stop words, and averages *containment* (shared words ÷ the shorter title) with *overlap* (shared ÷ all words). "Using the Fiber Laser" vs "Using the Fiber Laser & Vinyl Cutter" scores 0.80.
   - Score ≥ `MATCH_SCORE` (0.75) with a time fit → **MATCHED**: shown with the confidence, the reason and any differences in time, title or price line. The Discord event is never edited or cancelled. The one exception is a cover image: see [Cover images](#cover-images).
   - **REVIEW** instead of CREATE when two strong candidates are within `AMBIGUITY_MARGIN` (0.10) of each other, the best score is between `REVIEW_SCORE` (0.40) and 0.75, a strong title starts outside the window but within `NEAR_MISS_WINDOW` (24 hours), or the Discord event already matched another Meetup event.
   - Recurring Discord events (`recurrence_rule`) are expanded into dates (daily, weekly, monthly by nth weekday or day, yearly) at the same local wall-clock time, so each Meetup date matches its own occurrence. Moved or cancelled dates come from `guild_scheduled_event_exceptions`, keyed by the snowflake of the original start. Discord does not document that field publicly; it is what the API returns today.
5. **Plan.**

| Action | When |
| --- | --- |
| CREATE | A future feed event has no matching bot event. |
| UPDATE | A bot event differs in name, description, start, end or location, or its Meetup image changed (see [Cover images](#cover-images)). The plan lists each field diff. |
| CANCEL | A future, still-scheduled bot event is gone from the feed or marked `STATUS:CANCELLED` on Meetup. CANCEL also covers a duplicate bot event for the same UID (the oldest is kept). |
| MATCHED | A hand-made Discord event already covers the Meetup event. Nothing is done to it, except adding a cover if it has none. |
| REVIEW | A hand-made Discord event might cover it. Nothing is created until a person decides. |
| SKIP | Past or already started events, events a moderator cancelled in Discord, events up to date, other creators' events with a marker for an event not in the feed, unreadable entries and `RRULE` series. Meetup expands repeats into separate events, so the sync does not expand `RRULE` itself. |

Past bot events that drop out of the feed are left alone. Hand-made Discord events that match nothing (board meetings and so on) are not part of the plan; they appear in the gap report.

## Venues

The iCal feed has no `LOCATION`, but each event page (the feed's `URL`) has a JSON-LD `Event` in a `<script type="application/ld+json">` block. Unless `meetup_fetch_venues` is off, `VenueLookup` fetches the page of each upcoming, uncancelled feed event that has no `LOCATION`, and reads the venue from it:

- A `Place` becomes `Name, street address`. The name is left out when the street address already contains it. With no street address, the town and state are used.
- An online-only event (`OnlineEventAttendanceMode`, or only a `VirtualLocation`) becomes `Online event: <event URL>`. A hybrid event keeps its place and adds ` (also online)`.
- A page with no usable JSON-LD gives no venue, so the event falls back to `meetup_default_location`.

The lookup is careful with Meetup:

- It only fetches `https://www.meetup.com/` URLs. Other URLs are refused without a request. A redirect is followed (up to 3) only if it stays on `www.meetup.com`.
- Each fetch has a 15-second timeout, sends `User-Agent: CFMG-Discord-Bot/1.0 (Meetup venue lookup)` and reads at most 2 MiB.
- Each URL is fetched at most once per run. Keep one `VenueLookup` for the life of the bot. It then caches a venue (or a page with none) for 12 hours and a failure for 30 minutes, so an hourly sync fetches each page about twice a day.
- A failed fetch is logged as a warning and never stops the sync. The event reuses the last venue found for it, if any. If there is none, the plan keeps the location already on the bot's Discord event instead of changing it to the default. A new event uses the default.

## Cover images

The same JSON-LD `Event` lists the event's hero image in `image`, usually as several sizes such as `https://secure-content.meetupstatic.com/images/classic-events/<id>/676x676.jpg`, `676x507.jpg` and `676x380.jpg`. `VenueLookup` reads it from the page it already fetched for the venue and caches it with the venue; there is no second page fetch. With `meetup_fetch_venues` off but `meetup_sync_cover_images` on, the pages are still read, for the image only.

- **Which size.** The largest listed: by the `WxH` in Meetup's file name, or an `ImageObject`'s `width` and `height`. A `meetupstatic.com` URL beats any other host. Equal sizes go to the shape nearest Discord's recommended 800×320. Nothing is resized; Discord crops the cover itself.
- **When it is sent.** Discord takes `image` as a base64 data URI on create and edit. A CREATE (and a REVIEW, if someone creates it) carries the cover. For the bot's own events, the SQLite table `meetup_event_covers` (`guild_id, discord_event_id → image_url`) remembers the image URL last applied, so an hourly sync re-uploads only when the Meetup image changes. That shows up as an UPDATE with an `image` change. An event whose page has no image, or whose page failed to load, keeps its current cover; the sync never removes one.
- **Hand-made events.** A MATCHED event made by a person gets a cover only if it has none (`image` is null in the Discord API) and is not a recurring series, since a series has one cover for every date. Only the cover is set; nothing else about it changes. A cover someone already chose is never replaced.
- **Download.** Only `https` URLs on `meetupstatic.com` or its subdomains are downloaded, and a redirect is followed (up to 3) only if it stays there. Each download has a 20-second timeout, sends the same User-Agent and an `Accept` without WebP (meetupstatic.com otherwise serves WebP for a `.jpg` URL), and is refused unless the `Content-Type` is `image/jpeg`, `image/png`, `image/gif` or `image/webp`, the bytes start like that type, and it is at most 8 MB.
- **Failure.** `cover_fields(item, fields)` adds the data URI to the create or edit fields when the download works. If it fails, it logs a warning and returns the fields without `image`, so the event is still created or updated, and the URL is not recorded, so the next sync tries again.

## Gap report

After the plan, the dry run prints a gap report:

- **On Meetup, missing from Discord**: the CREATEs (and, separately, the REVIEWs).
- **In Discord, missing from Meetup**: future hand-made events, up to the end of the last day the feed covers. Meetup's feed lists only about the next 10 events, so later Discord events are listed as **beyond feed horizon** instead of missing, and each recurring series shows its next date past the report.
- **Matched**: each pair with its differences (time, title, price line).
- **Side by side**: one row per event with its time in each list (Meetup / Discord, plus Facebook with `--facebook`), `MISSING`, or `(beyond)` past the end of that list. Rows note differing titles and flag differing times as **check with the organizer**, collected again at the end.

## Configuration

These app options are in `config.yaml`. The sync is off by default.

| Option | Default | Purpose |
| --- | --- | --- |
| `meetup_sync_enabled` | `false` | Master switch for a future live sync. |
| `meetup_ical_url` | the CFMG group feed | Public iCal URL. Must be `https`. |
| `meetup_announce_channel_id` | blank | Optional text channel for announcing newly created events. |
| `meetup_sync_interval_minutes` | `60` | Time between syncs, from 15 to 1440 minutes. |
| `meetup_default_location` | Cape Fear Makers Guild, 808 S 17th Street, Wilmington, NC | Location for events with no `LOCATION` and no venue from the event page. Set it to blank to use the Meetup link instead. |
| `meetup_fetch_venues` | `true` | Look up each event's venue on its Meetup page. Turn it off from the app's **Configuration** tab to stop using page venues. |
| `meetup_sync_cover_images` | `true` | Set each Discord event's cover from the Meetup event's image (see [Cover images](#cover-images)). With both this and `meetup_fetch_venues` off, no event pages are fetched. |

`meetup_settings(configuration)` validates these options.

## Dry run

This needs no Discord token. Run it from `addons/cfmg_occupancy` in the test virtual environment, which provides `aiohttp`.

```sh
cd addons/cfmg_occupancy
python -m meetup_events --dry-run                       # live feed, no existing Discord events
python -m meetup_events --dry-run \
    --existing ../../tests/fixtures/meetup/discord_events.json   # simulate existing events
python -m meetup_events --dry-run --ics feed.ics --now 2026-12-09T13:40:00Z
python -m meetup_events --dry-run \
    --existing ../../tests/fixtures/discord_events_2026-12-09.json \
    --facebook ../../tests/fixtures/facebook_events_2026-12-09.json   # CFMG's real Discord and Facebook lists
```

`tests/fixtures/discord_events_2026-12-09.json` is CFMG's Discord events list on 2026-12-09, copied by hand from a screenshot: all made by people, with the monthly Open House and Input Output series (the latter with Feb 3 and Mar 3 moved to 6:00 PM). IDs are synthetic and end times are assumed to be an hour. `tests/fixtures/facebook_events_2026-12-09.json` is the Facebook page's upcoming events from the same day. Facebook has no API for this, so that list stays manual: `{"timezone": "America/New_York", "events": [{"name", "start", "end"?, "location"?, "note"?}]}`, with times local to `timezone` unless they carry an offset.

Other flags:

- `--options /data/options.json` reads the `meetup_*` settings from the app options.
- `--map-db /data/meetup_events.sqlite3 --guild-id …` opens the UID map read-only.
- `--bot-user-id` overrides the bot ID set in the fixture.
- `--timezone` sets the time zone for display and for the same-day matching rule (default `America/New_York`).
- `--facebook` adds the Facebook column to the gap report.
- `--venues fetch|off|DIR` controls the venue and image lookup: `fetch` the event pages, `off`, or read saved pages from `DIR/<event id>.html` (no network). The default is `fetch` for the live feed (`off` if both `meetup_fetch_venues` and `meetup_sync_cover_images` are false) and `off` with `--ics`.
- `--check-covers` also downloads each cover the plan would send, with the same checks as the sync, and prints its size and type or why it was refused. `tests/fixtures/meetup/pages` has saved pages for the 2026-12-09 feed (one real, three synthetic).

A `Covers:` header line counts the upcoming events with a Meetup image and the covers the plan would send. Each CREATE, UPDATE, MATCHED, REVIEW and up-to-date SKIP has a `Cover:` line with the image URL it would set, or `none (...)` with the reason: no image on the page, the page fetch failed, not a `meetupstatic.com` URL, unchanged since last applied, a hand-made event that already has a cover or is a series, or the option is off.

Each CREATE's `Where:` line says where the location came from (`feed`, `page`, `default` or `event URL`) and why a page lookup failed. A **Locations** section after the plan lists every upcoming feed event's location and its source, and marks any that are not the default location `NOT THE SHOP`.

The fixture is Discord API JSON for guild scheduled events. It can be a bare list or `{"bot_user_id": "…", "events": [...]}`. The output lists each CREATE, UPDATE (with field diffs), CANCEL, MATCHED and REVIEW (with confidence and reason) and SKIP (with a reason), a summary line, and then the gap report.

## What going live needs

- **Hardik's buy-in.** It's his repository and his bot.
- **A bot with Manage Events.** Discord calls the permission *Create Events* / *Manage Events* (`MANAGE_EVENTS`). The bot needs **Send Messages** in the announce channel if one is set. The current intents (`guilds`) are enough to list scheduled events.
- **Wiring in `bot.py`.** Read `meetup_settings` in `OccupancyBot.__init__`. If the sync is enabled, initialize `MeetupEventMap` in `setup_hook` and start a loop like `poll_home_assistant`. Each `meetup_sync_interval_minutes`, the loop should:
  1. fetch the feed with `fetch_feed` and, if `meetup_fetch_venues` is on, fill in venues with `await self.venue_lookup.apply(feed, now=now, session=session)`, using a `VenueLookup` created once in `__init__`;
  2. list `guild.fetch_scheduled_events()` and convert each event to a `DiscordEvent` (`creator_id`, `description`, start and end times, `location`, `status`, plus `recurrence_rule` and exceptions so hand-made series are matched);
  3. run `plan_sync` with `bot_user_id=self.user.id`;
  4. apply the plan, passing `covers=self.event_map.covers(guild.id)` and `cover_images=settings.cover_images` to `plan_sync`. REVIEW and SKIP need nothing; REVIEW could be posted to moderators. CREATE becomes `guild.create_scheduled_event(entity_type=external, location=…, end_time=…)`, followed by `MeetupEventMap.record` and an optional announcement. UPDATE becomes `event.edit(...)`. CANCEL becomes `event.cancel()`, followed by `forget`. MATCHED needs nothing unless it has a `cover`; then edit only the image. For any item with a `cover`, build the fields with `fields, applied = await cover_fields(item, fields, session=session)`; skip an edit whose only change was the image if `applied` is None, and call `record_cover(guild.id, event.id, applied)` after Discord accepts it. The data URI goes straight to the REST field `image`; with discord.py, pass `image=` the downloaded bytes instead.

  Log only exception types, as the rest of the bot does. Feed or HTTP errors should skip that run, not cancel anything. `plan_sync` already refuses to cancel when the feed has no readable events.
- **Dockerfile.** Add `meetup_events.py` to the `COPY` line. Bump the app `version` so Home Assistant shows the new options.
- **Limits.** Discord allows 100 scheduled events per server, and Meetup currently lists about 10 at a time.
