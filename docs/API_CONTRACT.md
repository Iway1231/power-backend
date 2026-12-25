# Android API Contract

Base URL examples:

- Local Wi-Fi: `http://192.168.0.119:8000`
- Production: use an HTTPS domain. Do not ship a home/LAN IP in the release app.

## Authentication

The backend supports an optional shared API key. In production configure `API_KEY` and `API_KEY_REQUIRED=true`, then send:

```http
X-API-Key: <key>
```

The key is a shared transport gate, not a permanent secret: Android APKs can be inspected. Use HTTPS, rate limiting, and rotate the key when needed. Health and OpenAPI discovery remain public.

## Address Selection

```http
GET /api/v1/loe/cities
GET /api/v1/loe/streets?city=Шкло
GET /api/v1/loe/buildings?city=Шкло&street=1-го%20Травня
GET /api/v1/loe/lookup?city=Шкло&street=1-го%20Травня&building=1
```

The configured `LOE_OTG_ID=73` limits the city list to the Novoyavorivsk community. The lookup response contains the selected building and its groups:

```json
{
  "building": "1",
  "loe": {"gpv": "2.2", "gav": "6", "sgav": null, "achr": "4 (48.8Гц)", "gvsp": null},
  "disconnection_task": false,
  "planned_replace_counter": false,
  "city": "Шкло",
  "street": "1-го Травня"
}
```

## Status

```http
GET /api/v1/my-status?operator=loe&city=Шкло&street=1-го%20Травня&building=1
GET /api/v1/mobile/home?operator=loe&city=Шкло&street=1-го%20Травня&building=1&include_water=false
```

`/mobile/home` returns `schema_version`, `updated_at`, `overall_status`, `primary`, and `sections`. Each section contains `id`, `label`, `operator`, `has_outage`, `status`, `title`, `subtitle`, `details`, `date`, `outages`, `intervals`, `source_available`, and `source`.

`status` and `has_outage` describe the current moment, in `/my-status` too. Later outages of the day are in `outages` and `intervals`, and the ones in progress are in `active_intervals`.

When the electricity source has no data, `/mobile/home` still returns `200` with the other sections: the electricity section has `status` `UNKNOWN`, `has_outage` `null`, and `source_available` `false`. The other two endpoints tell a missing schedule from a failure:

- The channel was read and has no schedule for today yet: `/my-status` returns `200` with `status` `UNKNOWN`, `has_outage` `null`, `date` `null`, and `source_available` `false`. `/status` returns `503` with the code `schedule_not_published`; it stays an error because the installed app replaces its cached schedule with any `200` answer and would then show that no outages were found.
- The channel could not be read, or a recent post in it was not understood: both return `503` with the code `http_error`.

In `/status`, each entry of `groups` has a `status`: `OFF` (outages are listed), `ON` (the schedule shows no outages), or `UNKNOWN` (the group could not be read from the schedule image, so its `outages` are empty). `/my-status` returns `has_outage` `null` for an `UNKNOWN` group.

A group whose hours were read only in part has `incomplete` `true`: the listed outages are correct, but there may be more, so do not show the rest of the day as having power. `/my-status` then returns `OFF` during a listed outage and `UNKNOWN` at any other time, with `incomplete` `true` while listed outages remain. The mark disappears when a later channel post names the group or cancels all limits.

### Outages outside the schedule

For a Naftogaz group, the electricity section of `/mobile/home` has `notices`: accidents (`kind` `emergency`), `switching`, and `repair` works that the channel announced separately. They are there even when no schedule is published, and stay for 3 hours after their end.

```json
{
  "id": "nya_merezhi/479",
  "url": "https://t.me/nya_merezhi/479",
  "published_at": "2026-12-08T08:09:03+02:00",
  "kind": "emergency",
  "reason": null,
  "start": "2026-12-08T08:09:03+02:00",
  "end": "2026-12-08T08:19:23+02:00",
  "end_estimated": false,
  "end_known": true,
  "restored_at": "2026-12-08T08:19:23+02:00",
  "scope": "GROUPS",
  "groups": ["2.1", "3.1"],
  "addresses": [],
  "entities": [],
  "except_entities": []
}
```

- `scope`: `GROUPS` - everyone in `groups`; `PLACES` - only the listed `addresses` (`street`, `buildings`, and `locality` with its `group` when the post names a village; no buildings means the whole street) and `entities`, so every group gets it and the app compares the saved address; `UNKNOWN` - the post does not say who is affected, so do not show anyone as switched off.
- `reason` is a phrase from the post, in Ukrainian, or `null`.
- `end_known` `false` means that the channel gave no end: `end` is then 3 hours after the start. `end_estimated` marks any end that is not exact.
- `restored_at` is set when the channel reports that power is back.

The same outages, except `UNKNOWN` ones, are in `intervals` of `/status` with `notice_id`, `kind`, `reason`, `end_estimated`, and `end_known`. When a post changed the hours of the schedule, `/status` has `change` with `published_at`, `reason`, and `cancelled` (`true` when all outages were called off until the end of the day).

## Water

```http
GET /api/v1/water/status
```

`notices` lists every current and upcoming outage, most relevant first; it is empty when there are none. Outages in different places can overlap, so look for the user's address in the `locations` of each notice (no `locations` means the whole community). Each notice has its own `has_outage`: `true` now, `false` later, `null` when the notice does not give enough hours to tell.

The fields next to `notices` repeat the first notice. App versions up to 1.0.4 read only those, so keep them.

## Error Contract

Errors use this shape. Unknown paths answer `404` with `{"detail": "Not Found"}`, and `401` and `429` have the request ID only in the `X-Request-ID` header:

```json
{
  "error": {
    "code": "upstream_unavailable",
    "message": "An upstream data source is temporarily unavailable",
    "request_id": "..."
  }
}
```

Important codes:

- `validation_error` (`422`) - invalid query parameters;
- `invalid_api_key` (`401`) - missing or incorrect key;
- `rate_limit_exceeded` (`429`) - retry after the `Retry-After` header;
- `upstream_unavailable` (`503`) - retry with backoff;
- `schedule_not_published` (`503`, only `/status`) - the source works but has no schedule for today yet, so an immediate retry does not help;
- `http_error` (`404`, only `/loe/streets` and `/loe/buildings`) - unknown city or street; the reason is inside the text of `message`.

A selection mismatch in `/loe/lookup` and `/my-status` is not an HTTP error: they answer `200` with `error` set to `city_not_found`, `street_not_found`, or `building_not_found`.

Android should show a cached result for temporary `429`/`503` failures, retry with exponential backoff, and display `request_id` when asking for support.

## Wi-Fi and Mobile Internet Checklist

1. Start the server on `0.0.0.0`, not only `127.0.0.1`.
2. On Wi-Fi, open `/api/v1/health` using the computer's LAN IP.
3. For LTE/mobile internet, deploy the API behind HTTPS on a public host or use a secure tunnel. `192.168.x.x` works only inside the same local network.
4. Verify `/api/v1/health`, `/api/v1/loe/cities`, and `/api/v1/mobile/home` from the Android device.
5. Do not expose port `8000` directly to the internet without HTTPS, authentication, and a reverse proxy.