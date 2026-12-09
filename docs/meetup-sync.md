# Meetup event sync (proof of concept)

`addons/cfmg_occupancy/meetup_events.py` reads the guild's public Meetup iCal feed and works out how Discord's scheduled events would change to match it. This is a dry-run proof of concept. The bot does not import the module yet, and nothing here calls Discord.

## How it works

1. **Fetch and parse.** The module downloads `meetup_ical_url` (1 MiB cap) and parses each `VEVENT`. The parser unfolds continuation lines as bytes before decoding, because Meetup folds lines at 75 octets and can split a UTF-8 character. It also unescapes `\n \, \; \\`. Times can be UTC (`Z`), `TZID` (IANA names, or Windows names mapped through the feed's `VTIMEZONE` `X-LIC-LOCATION`), floating or all-day (`VALUE=DATE`), with `DTEND`, `DURATION` or a default length. DST conversion uses `zoneinfo`. An entry it cannot read is reported as SKIP and does not stop the sync.
2. **Shape for Discord.** Each event becomes an **external** scheduled event (guild-only) with:
   - the name, cut to 100 characters;
   - the description, cut to 1000 characters, with Meetup's repeated group name removed, followed by the event URL and a final marker line, `Meetup sync ID: <iCal UID>`. The marker is never truncated;
   - the location (100 characters). The current feed has no `LOCATION`, so this falls back to `meetup_default_location` and then to the Meetup event URL.
3. **Match.** The iCal `UID` is the key. Existing Discord events are matched first through the SQLite map at `/data/meetup_events.sqlite3` (`guild_id, uid → discord_event_id`) and then through the marker line. An event counts as the sync's own only if **the bot created it**. Events from other creators are never changed, even when they carry a marker.
4. **Plan.**

| Action | When |
| --- | --- |
| CREATE | A future feed event has no matching bot event. |
| UPDATE | A bot event differs in name, description, start, end or location. The plan lists each field diff. |
| CANCEL | A future, still-scheduled bot event is gone from the feed or marked `STATUS:CANCELLED` on Meetup. CANCEL also covers a duplicate bot event for the same UID (the oldest is kept). |
| SKIP | Past or already started events, events a moderator cancelled in Discord, events up to date, other creators' events with a marker, unreadable entries and `RRULE` series. Meetup expands repeats into separate events, so the sync does not expand `RRULE` itself. |

Past bot events that drop out of the feed are left alone. Discord events without a marker (board meetings and so on) are not part of the sync and do not appear in the plan.

## Configuration

These app options are in `config.yaml`. The sync is off by default.

| Option | Default | Purpose |
| --- | --- | --- |
| `meetup_sync_enabled` | `false` | Master switch for a future live sync. |
| `meetup_ical_url` | the CFMG group feed | Public iCal URL. Must be `https`. |
| `meetup_announce_channel_id` | blank | Optional text channel for announcing newly created events. |
| `meetup_sync_interval_minutes` | `60` | Time between syncs, from 15 to 1440 minutes. |
| `meetup_default_location` | Cape Fear Makers Guild, 808 S 17th Street, Wilmington, NC | Location for events without a `LOCATION` (the Meetup feed currently has none; the address is on each event page). Set it to blank to use the Meetup link instead. |

`meetup_settings(configuration)` validates these options.

## Dry run

This needs no Discord token. Run it from `addons/cfmg_occupancy` in the test virtual environment, which provides `aiohttp`.

```sh
cd addons/cfmg_occupancy
python -m meetup_events --dry-run                       # live feed, no existing Discord events
python -m meetup_events --dry-run \
    --existing ../../tests/fixtures/meetup/discord_events.json   # simulate existing events
python -m meetup_events --dry-run --ics feed.ics --now 2026-12-09T13:40:00Z
```

Other flags:

- `--options /data/options.json` reads the `meetup_*` settings from the app options.
- `--map-db /data/meetup_events.sqlite3 --guild-id …` opens the UID map read-only.
- `--bot-user-id` overrides the bot ID set in the fixture.
- `--timezone` changes the display time zone, which defaults to `America/New_York`.

The fixture is Discord API JSON for guild scheduled events. It can be a bare list or `{"bot_user_id": "…", "events": [...]}`. The output lists each CREATE, UPDATE (with field diffs), CANCEL and SKIP (with a reason), followed by a summary line.

## What going live needs

- **Hardik's buy-in.** It's his repository and his bot.
- **A bot with Manage Events.** Discord calls the permission *Create Events* / *Manage Events* (`MANAGE_EVENTS`). The bot needs **Send Messages** in the announce channel if one is set. The current intents (`guilds`) are enough to list scheduled events.
- **Wiring in `bot.py`.** Read `meetup_settings` in `OccupancyBot.__init__`. If the sync is enabled, initialize `MeetupEventMap` in `setup_hook` and start a loop like `poll_home_assistant`. Each `meetup_sync_interval_minutes`, the loop should:
  1. fetch the feed with `fetch_feed`;
  2. list `guild.fetch_scheduled_events()` and convert each event to a `DiscordEvent` (`creator_id`, `description`, start and end times, `location`, `status`);
  3. run `plan_sync` with `bot_user_id=self.user.id`;
  4. apply the plan. CREATE becomes `guild.create_scheduled_event(entity_type=external, location=…, end_time=…)`, followed by `MeetupEventMap.record` and an optional announcement. UPDATE becomes `event.edit(...)`. CANCEL becomes `event.cancel()`, followed by `forget`.

  Log only exception types, as the rest of the bot does. Feed or HTTP errors should skip that run, not cancel anything. `plan_sync` already refuses to cancel when the feed has no readable events.
- **Dockerfile.** Add `meetup_events.py` to the `COPY` line. Bump the app `version` so Home Assistant shows the new options.
- **Limits.** Discord allows 100 scheduled events per server, and Meetup currently lists about 10 at a time.
