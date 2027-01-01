# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project follows [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- Professional open-source repository structure.
- Validated runtime settings and production configuration examples.
- Security headers, request IDs, rate limiting, and structured logging.
- Docker, Docker Compose, CI, and release workflow scaffolding.
- Water outage parser and endpoint for Novoyavorivskvodokanal Telegram posts.
- Water notices published as pictures are recognized, including their address plates.
- `/recognition/status` lists recent channel posts and schedule images that could not be read, for the server monitoring.
- Accidents, switching, and repairs announced outside the schedule are read with their reason, hours, groups, and exact buildings. `/mobile/home` lists them in `notices`, even when there is no schedule for the day.
- A post or poster about restored power ends an accident at once.
- The accident and restoration posters are recognized without a caption.
- `/status` tells in `change` when and why a post changed or cancelled the schedule.
- `/water/status` lists every current and upcoming water outage in `notices`, so an outage in one place no longer hides another. The existing fields are unchanged.

- `/status/tomorrow` and `tomorrow` of a Lvivoblenergo address give the schedule of the next day, so the app can remind about an outage at midnight.
- Documentation in Ukrainian: API reference, architecture, and setup and operation.

### Fixed

- The date on a schedule image is compared with the day of its post, so a misread date is read again instead of being used.
- A line with hours that was skipped on a schedule of the new design is noticed.
- Overlapping hours, unusual minutes, and times that no other group has are read again.
- Water outages at night, until 24:00, and for several days are no longer lost, and an outage without an end no longer disappears at midnight.
- Repairs for several days are shown on every day, not only on the last one.
- A post that answers another post is read by its own text, not by the quote.
- Hours in a text post no longer replace the schedule of all groups.
- Ю. Липи 9 belongs only to group 3.1.
- «Польтраст» is spelled as in the operator's list.
- All unknown paths share one request limit, a limit never outlives its window, and old counters are removed without Redis too.
- A long `Retry-After` of an upstream service no longer holds requests, and an unexpected answer of Lvivoblenergo no longer gives `500`.
- Logs and `/cache/status` no longer tell which addresses were looked up.

- A repair notice that lists several streets or buildings no longer loses all but the first or covers a whole street, and dates like "25.09.26" or "9 грудня" and two sets of hours are read.
- The water status no longer becomes unknown between refreshes or without Redis, and follows Kyiv time in a UTC container.
- Water notices use the address names of the Android app, so the app can match them to a saved address.

- A schedule group that could not be read from the image is reported as `UNKNOWN` instead of having power.
- Schedule cards are found on the image itself, so uneven margins no longer give a group the hours of its neighbour.
- Hours touched by the heading, hours until 24:00, and hours with a stray space are read correctly.
- Schedule images are read the same on every CPU, and a line with hours that OCR skipped is noticed and read again.
- `/my-status` shows an emergency outage on a day without scheduled outages and stops showing it once it is over.
- An outage that affects a group only partly ("частково") is limited to the places named in the post.
- A group whose hours were read only in part is marked `incomplete`, and the rest of its day is unknown instead of having power.
- `/my-status` answers `UNKNOWN` instead of `503` while today's schedule is not published, and `/status` names this case with the error code `schedule_not_published`.

### Changed

- Runtime data is written under a configurable data directory.
- API routes now include request validation metadata and OpenAPI tags.
- A group is reported as switched off only while its outage lasts, not for the whole day before it.
- The home screen still shows water when there is no electricity data, instead of failing with `503`.
- Lvivoblenergo city and street lists are cached for a day, so most address lookups need one upstream request instead of three. Outage groups are still refreshed every 5 minutes.
- Different Lvivoblenergo address lookups run in parallel (4 at a time by default), and identical ones share one request.
- Schedule images are recognized once and in a single Tesseract process per tile set, which greatly reduces CPU load.
- Schedule times are read more accurately, and unclear groups are read again at a larger scale.
- Telegram text posts now change the day's schedule (cancellations, restarts, partial limits, extensions), and emergency outages are shown next to it instead of replacing it.

## [1.0.0] - 2026-07-04

### Added

- Initial release-ready backend for electricity and water outage status.
- Naftogaz schedule parsing from Telegram text and OCR images.
- Lvivoblenergo address lookup and cache status endpoints.
- Android-friendly bootstrap and personal status endpoints.
