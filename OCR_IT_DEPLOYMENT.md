# OCR Integration Test Environment

This directory is isolated from production and staging. It uses project
`power-backend-ocr-it-20261025`, API port `127.0.0.1:18080`, a private Docker
network, and two uniquely named volumes.

## Source and safety

The source base is commit `c43da715caefcb81d0671fa6062de02e3d23df6b` with the
OCR concurrency patch applied locally. Do not copy production `.env`, secrets,
status files, Redis data, or Docker volumes into this directory.

The example environment file contains no credentials. The Compose file uses
explicit `environment` values and does not load `.env` or any production env
file.

## Configuration cross-check

The variables used here are supported by `app/config.py`:

- `ENVIRONMENT=test`
- `APP_VERSION=ocr-integration-20261025`
- `HOST=0.0.0.0`
- `PORT=18080`
- `REDIS_URL=redis://redis-it:6379/0`
- `REDIS_KEY_PREFIX=power-backend-it-20261025`
- `DATA_DIR=/app/data`
- `TESSDATA_PREFIX=/usr/share/tesseract-ocr/5/tessdata`
- `ALLOWED_HOSTS` and `CORS_ORIGINS`

`PORT` is also passed to Uvicorn explicitly because the Dockerfile command
defaults to port 8000. The healthcheck is therefore overridden to use 18080.
`REDIS_KEY_PREFIX` prevents collisions with production keys. `DATA_DIR` is
mounted only to the test data volume.

## Transfer to Debian

Use a controlled transfer into a new directory. Do not overwrite an existing
directory:

    test ! -e ~/power-backend-ocr-it-20261025
    mkdir ~/power-backend-ocr-it-20261025

The first command is read-only. The second creates the test directory and
requires approval. Transfer only the isolated worktree contents, including
`compose.ocr-it.yml`, `.env.integration.example`, application files, tests and
Docker build inputs. Do not transfer `.env`, `data/`, `history/`, backups or
production credentials.

## Preflight before starting

Run from the transferred directory. These commands are read-only:

    git rev-parse HEAD
    git status --short --branch
    sudo docker compose --env-file .env.integration.example -f compose.ocr-it.yml -p power-backend-ocr-it-20261025 config
    docker ps --format '{{.Names}}\t{{.Image}}\t{{.Ports}}'
    docker volume ls --format '{{.Name}}'
    docker network ls --format '{{.Name}}'
    ss -ltn | grep -E ':8000|:18000|:18080' || true
    sudo docker compose --env-file .env.integration.example -f compose.ocr-it.yml -p power-backend-ocr-it-20261025 config | grep -E 'REDIS_URL|REDIS_KEY_PREFIX|DATA_DIR|18080|power-backend-ocr-it-20261025'
    sudo docker compose --env-file .env.integration.example -f compose.ocr-it.yml -p power-backend-ocr-it-20261025 config | grep -E 'power-backend-api-1|power-backend-staging|power-backend_default|power-backend_power_data|power-backend_redis_data|:8000|:18000' && echo 'FORBIDDEN REFERENCE FOUND' || true

Expected HEAD is the recorded base plus the applied patch. The Compose output
must show only the test image, port 18080, test network and test volumes. The
existing production port 8000 and staging port 18000 must remain untouched. The
first grep confirms the test Redis URL, key prefix, data path and resources;
the second grep must produce no output.
Stop if any production name, volume, network, env file or port appears.

## Manual start command

Only after the preflight is reviewed by an administrator, run:

    sudo docker compose --env-file .env.integration.example -f compose.ocr-it.yml -p power-backend-ocr-it-20261025 up -d --build

This is state-changing. It creates only the explicitly named test containers,
network and volumes. It must not be run against the production directory or
Compose file.

## Post-start checks

    sudo docker compose --env-file .env.integration.example -f compose.ocr-it.yml -p power-backend-ocr-it-20261025 ps
    curl --fail --max-time 5 http://127.0.0.1:18080/api/v1/health
    curl --max-time 5 -i http://127.0.0.1:18080/api/v1/status
    sudo docker compose --env-file .env.integration.example -f compose.ocr-it.yml -p power-backend-ocr-it-20261025 logs --tail=100 api-it

Confirm that API health is healthy, Redis is the test container, and API
responses do not wait for OCR on a cache-ready request. Check logs for the
test Redis hostname and test data path only.

## Logs and inspection

    sudo docker compose --env-file .env.integration.example -f compose.ocr-it.yml -p power-backend-ocr-it-20261025 logs -f api-it
    sudo docker compose --env-file .env.integration.example -f compose.ocr-it.yml -p power-backend-ocr-it-20261025 exec -T redis-it redis-cli --scan --pattern 'power-backend-it-20261025:*'

The second command reads only test-prefixed keys. Do not run Redis commands
without the `redis-it` service and test prefix.

## Stop and cleanup

To stop only the test services, without removing volumes:

    sudo docker compose --env-file .env.integration.example -f compose.ocr-it.yml -p power-backend-ocr-it-20261025 stop

To remove only the test containers and network after approval:

    sudo docker compose --env-file .env.integration.example -f compose.ocr-it.yml -p power-backend-ocr-it-20261025 down

Do not use `down -v` unless test data has been explicitly approved for
deletion. Never use `docker system prune` or wildcard removal commands.

## Production/staging isolation checklist

- Production API remains on `127.0.0.1:8000`.
- Staging API remains on `127.0.0.1:18000`.
- Test API alone uses `127.0.0.1:18080`.
- Test Redis is reachable only on the private test network.
- Test volumes have the `power-backend-ocr-it-20261025` prefix.
- Test network has the same unique prefix.
- No production `.env`, credentials, data, volumes or networks are referenced.
- `docker compose config` is reviewed before `up`.
