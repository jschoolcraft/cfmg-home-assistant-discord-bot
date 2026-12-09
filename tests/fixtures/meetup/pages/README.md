# Saved Meetup event pages

Pages for the venue lookup, named `<event id>.html` after the last segment of the event URL. Use them
with `python -m meetup_events --dry-run --ics … --venues tests/fixtures/meetup/pages`. Each page is
trimmed to its `<script type="application/ld+json">` blocks.

| File | Event in `cfmg_feed_2026-12-09.ics` | What it is |
| --- | --- | --- |
| `317653188.html` | Using the Melco Embroidery Machine | Real page (2026-12-09): venue at the shop. |
| `316796979.html` | Get Your Digital Life Together | **Synthetic**: venue moved to Flying Machine Brewing Company (the address is illustrative). |
| `317650384.html` | Woodworking Workshop (Dec 14) | **Synthetic**: the Event JSON-LD is truncated, so it is invalid. |
| `900000001.html` | none | **Synthetic**: an online-only event (`OnlineEventAttendanceMode`, `VirtualLocation`). |

On 2026-12-09 every real event page in the feed listed the shop. Feed events without a saved page
count as failed fetches and fall back to `meetup_default_location`.
