# Power Backend

[![CI](https://github.com/Iway1231/power-backend/actions/workflows/ci.yml/badge.svg)](https://github.com/Iway1231/power-backend/actions/workflows/ci.yml)
[![Docker](https://img.shields.io/badge/docker-ready-2496ED?logo=docker&logoColor=white)](Dockerfile)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.127-009688?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![Python](https://img.shields.io/badge/python-3.10%2B-blue?logo=python&logoColor=white)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)

Power Backend is a production-oriented FastAPI service for utility outage data in the Novoyavorivsk community. It reads public Telegram posts, parses text and OCR-based schedule images, enriches results with local address/group mappings, and exposes mobile-friendly API endpoints for electricity and water outage status.

The project is designed to be simple enough for local civic tooling and structured enough for open-source collaboration: typed configuration, Docker support, CI, tests, security headers, rate limiting, health checks, and public contribution guidelines.

## Features

- Electricity outage parsing from Naftogaz Teplo Telegram posts.
- OCR support for group schedule images with Tesseract, OpenCV, and Ukrainian language data.
- Planned outage detection by group, village, street, and time interval.
- Lvivoblenergo address lookup integration for cities, streets, buildings, and account groups.
- Water outage notices from the public Novoyavorivskvodokanal Telegram channel.
- Android-friendly endpoints for operator selection, address dropdowns, bootstrap config, and personal status checks.
- In-memory caching with stale fallback for upstream address data.
- Validated environment configuration and safe defaults.
- Security headers, request IDs, rate limiting, structured logging, and Swagger/OpenAPI docs.

## Tech Stack

- **Python 3.10+**
- **FastAPI** and **Pydantic**
- **HTTPX** for upstream HTTP requests
- **BeautifulSoup** and **lxml** for Telegram HTML parsing
- **Tesseract OCR**, **OpenCV**, **Pillow**, and **NumPy** for image parsing
- **pytest** and **pytest-asyncio** for tests
- **Ruff** for linting and formatting
- **Docker** and **GitHub Actions** for delivery

## Quick Start

```powershell
python -m venv venv
venv\Scripts\activate
pip install -r requirements.txt -r requirements-dev.txt
copy .env.example .env
uvicorn app.main:app --reload
```

Open:

```text
http://127.0.0.1:8000/docs
http://127.0.0.1:8000/api/v1/health
```

Tesseract must be installed separately for OCR endpoints to parse local images reliably. The Docker image installs the required OCR packages automatically.

## Docker

Build and run with Docker Compose:

```powershell
copy .env.production.example .env
docker compose up --build
```

Or build the image directly:

```powershell
docker build -t power-backend .
docker run --rm -p 8000:8000 --env-file .env.production.example power-backend
```

The container exposes `GET /api/v1/health` as its healthcheck and stores runtime data in `/app/data`.

## API Examples

Health check:

```http
GET /api/v1/health
```

Recent channel posts that could not be read (`checked_at` is `null` until the first refresh):

```http
GET /api/v1/recognition/status
```

Current parsed electricity status:

```http
GET /api/v1/status
```


Mobile home payload:

```http
GET /api/v1/mobile/home?operator=naftogaz&group=2.1
GET /api/v1/mobile/home?operator=loe&city=Шкло&street=1-го%20Травня&building=1
```

Use this endpoint as the main Android screen payload. It returns a stable schema with `overall_status`, a primary electricity section, and an optional water section:

```json
{
  "schema_version": "1.0",
  "overall_status": "ON",
  "sections": [
    {
      "id": "electricity",
      "label": "Електроенергія",
      "status": "ON",
      "has_outage": false,
      "title": "Світло має бути",
      "details": []
    },
    {
      "id": "water",
      "label": "Вода",
      "status": "ON",
      "has_outage": false,
      "title": "Вода є",
      "details": []
    }
  ]
}
```

Pass `include_water=false` if the app needs only electricity data.

Personal status by Naftogaz group:

```http
GET /api/v1/my-status?operator=naftogaz&group=2.1
```

Lvivoblenergo address dropdowns:

```http
GET /api/v1/loe/cities
GET /api/v1/loe/streets?city=Шкло
GET /api/v1/loe/buildings?city=Шкло&street=1-го%20Травня
GET /api/v1/loe/lookup?city=Шкло&street=1-го%20Травня&building=1
```

Water outage notice:

```http
GET /api/v1/water/status
```

Example response:

```json
{
  "operator": "Новояворівськводоканал",
  "type": "WATER_OUTAGE",
  "message": "Тимчасове припинення водопостачання",
  "date": "2026-06-09",
  "from_time": "10:00",
  "to_time": "17:00",
  "locations": ["Зелена", "Львівська, буд. 3", "Когути"],
  "source": "telegram",
  "channel": "vodocanal_nya",
  "confidence": 1.0,
  "has_outage": true,
  "notices": [
    {
      "operator": "Новояворівськводоканал",
      "type": "WATER_OUTAGE",
      "message": "Тимчасове припинення водопостачання",
      "date": "2026-06-09",
      "from_time": "10:00",
      "to_time": "17:00",
      "locations": ["Зелена", "Львівська, буд. 3", "Когути"],
      "source": "telegram",
      "channel": "vodocanal_nya",
      "confidence": 1.0,
      "has_outage": true
    }
  ]
}
```

Several outages can be announced at once for different places. `notices` lists every current and upcoming one: current outages first, then by date and start time, and a newer post before an older one when these are equal. The other fields repeat the first notice for app versions up to 1.0.4. Without any notices the list is empty.

Notices published as pictures are recognized with Tesseract, once per picture. `locations` uses the address names of the Android app (`<street>, буд. <number>`, settlements without `с.`). An empty list means the whole community. `to_time` is `null` when the utility has not said when supply returns.

Swagger UI and OpenAPI JSON:

```text
http://127.0.0.1:8000/docs
http://127.0.0.1:8000/openapi.json
```

## Environment Variables

| Variable | Default | Description |
| --- | --- | --- |
| `APP_NAME` | `Power Schedule API` | Public API name. |
| `APP_VERSION` | `1.0.0` | Semantic application version. |
| `ENVIRONMENT` | `development` | `development`, `test`, or `production`. |
| `DEBUG` | `false` | Enables FastAPI debug mode. |
| `HOST` | `0.0.0.0` | Server host for deployment scripts. |
| `PORT` | `8000` | Server port. |
| `LOG_LEVEL` | `INFO` | Python log level. |
| `LOG_FORMAT` | `console` | `console` or `json`. |
| `CHANNEL_URL` | `https://t.me/s/nya_merezhi` | Naftogaz Telegram public mirror URL. |
| `WATER_CHANNEL_URL` | `https://t.me/s/vodocanal_nya` | Water utility Telegram public mirror URL. |
| `CITY_ID` | `novoyavorivsk` | Internal city identifier. |
| `CITY_NAME` | `Новояворівськ` | Display city name. |
| `REGION` | `Львівська область` | Display region name. |
| `OPERATOR` | `Нафтогаз Тепло` | Primary electricity operator name. |
| `TIMEZONE` | `Europe/Kyiv` | IANA timezone name. |
| `STATUS_CACHE_TTL_SECONDS` | `90` | Parsed status cache lifetime. |
| `LOE_CACHE_TTL_SECONDS` | `300` | Lvivoblenergo cache lifetime for buildings, outage groups, and the schedule. |
| `LOE_DIRECTORY_CACHE_TTL_SECONDS` | `86400` | Lvivoblenergo cache lifetime for city and street lists. Empty lists use the shorter lifetime above. |
| `LOE_OTG_ID` | `73` | Lvivoblenergo community filter for Novoyavorivsk OTG. |
| `LOE_MAX_CONCURRENT_REQUESTS` | `4` | Most requests sent to Lvivoblenergo at the same time. |
| `REQUEST_TIMEOUT_SECONDS` | `90` | Upstream HTTP timeout. |
| `UPSTREAM_RETRY_ATTEMPTS` | `2` | Retries for transient upstream failures. |
| `UPSTREAM_RETRY_BACKOFF_SECONDS` | `0.5` | Initial exponential backoff delay in seconds. |
| `STATUS_REFRESH_TIMEOUT_SECONDS` | `45` | Overall deadline for refreshing the electricity status. |
| `RATE_LIMIT_REQUESTS` | `120` | Requests allowed per window and route. |
| `RATE_LIMIT_WINDOW_SECONDS` | `60` | Rate limit window length. |
| `REDIS_URL` | empty | Optional Redis URL for shared rate limiting and response caching. |
| `REDIS_KEY_PREFIX` | `power-backend` | Prefix for Redis keys. |
| `API_KEY` | empty | Optional shared API key expected in the `X-API-Key` header. |
| `API_KEY_REQUIRED` | `false` | When `true`, protected routes reject requests without a valid key. |
| `CORS_ORIGINS` | empty | Comma-separated allowed origins. |
| `ALLOWED_HOSTS` | `*` | Comma-separated trusted hostnames. |
| `DATA_DIR` | `data` | Runtime data directory. |

## Documentation

Full documentation in Ukrainian is in [docs](docs/README.md): the [API reference](docs/API.md), the [architecture](docs/ARCHITECTURE.md), and [setup and operation](docs/OPERATIONS.md).

## Android API Contract

See [docs/API_CONTRACT.md](docs/API_CONTRACT.md) for the route contract, authentication, error codes, and Wi-Fi/LTE verification checklist.

## Project Structure

```text
app/
  api.py              # API routes and response composition
  config.py           # validated runtime settings
  errors.py           # consistent exception responses
  group_directory.py  # Naftogaz group/address mapping
  loe_api.py          # Lvivoblenergo API client and cache
  main.py             # FastAPI app factory and middleware
  middleware.py       # request IDs, security headers, rate limiting
  ocr.py              # OCR schedule parsing
  parser.py           # text post parsing
  schedule_updates.py # schedule changes announced in text posts
  telegram_html.py    # Telegram public HTML reader
  water.py            # water outage parser and endpoint
  water_ocr.py        # reads water notices published as pictures
  water_locations.py  # matches notice addresses to the app's address names
tests/                # regression and route tests
.github/              # CI, issue templates, PR template
Dockerfile            # production container image
docker-compose.yml    # local production-like stack
```

## Development

Run tests:

```powershell
python -m pytest -q
```

Run linting and formatting checks:

```powershell
ruff check .
ruff format --check .
```

Apply formatting:

```powershell
ruff format .
```

## Contributing

Contributions are welcome. Please read [CONTRIBUTING.md](CONTRIBUTING.md), follow the [Code of Conduct](CODE_OF_CONDUCT.md), and open an issue before larger changes.

Good first contributions include:

- adding more OCR regression images,
- improving address normalization,
- strengthening parser tests,
- documenting Android integration examples,
- improving deployment examples.

## Security

Please do not open public issues for vulnerabilities. Follow [SECURITY.md](SECURITY.md) for responsible disclosure.

## License

This project is licensed under the [MIT License](LICENSE).
