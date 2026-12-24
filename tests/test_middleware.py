import pytest
from fastapi import FastAPI

from app.middleware import ApiKeyMiddleware, RateLimitMiddleware, SecurityHeadersMiddleware


@pytest.mark.asyncio
async def test_security_headers_are_added(asgi_client_factory):
    application = FastAPI()
    application.add_middleware(SecurityHeadersMiddleware, production=True)

    @application.get("/")
    def root():
        return {"status": "ok"}

    async with asgi_client_factory(application) as client:
        response = await client.get("/")

    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-frame-options"] == "DENY"
    assert "max-age=31536000" in response.headers["strict-transport-security"]


@pytest.mark.asyncio
async def test_rate_limit_returns_429(asgi_client_factory):
    application = FastAPI()
    application.add_middleware(
        RateLimitMiddleware,
        requests=1,
        window_seconds=60,
    )

    @application.get("/")
    def root():
        return {"status": "ok"}

    async with asgi_client_factory(application) as client:
        assert (await client.get("/")).status_code == 200
        response = await client.get("/")

    assert response.status_code == 429
    assert response.json()["error"]["code"] == "rate_limit_exceeded"
    assert response.headers["retry-after"]


@pytest.mark.asyncio
async def test_api_key_middleware_is_disabled_without_key(asgi_client_factory):
    application = FastAPI()
    application.add_middleware(ApiKeyMiddleware, api_key=None, required=False)

    @application.get("/")
    def root():
        return {"status": "ok"}

    async with asgi_client_factory(application) as client:
        response = await client.get("/")

    assert response.status_code == 200


@pytest.mark.asyncio
async def test_api_key_middleware_rejects_missing_or_invalid_key(asgi_client_factory):
    application = FastAPI()
    application.add_middleware(ApiKeyMiddleware, api_key="secret", required=True)

    @application.get("/status")
    def status():
        return {"status": "ok"}

    async with asgi_client_factory(application) as client:
        missing = await client.get("/status")
        invalid = await client.get("/status", headers={"X-API-Key": "wrong"})
        valid = await client.get("/status", headers={"X-API-Key": "secret"})

    assert missing.status_code == 401
    assert invalid.status_code == 401
    assert valid.status_code == 200


@pytest.mark.asyncio
async def test_api_key_middleware_keeps_public_paths_open(asgi_client_factory):
    application = FastAPI()
    application.add_middleware(
        ApiKeyMiddleware,
        api_key="secret",
        required=True,
        excluded_paths={"/health"},
    )

    @application.get("/health")
    def health():
        return {"status": "ok"}

    async with asgi_client_factory(application) as client:
        response = await client.get("/health")

    assert response.status_code == 200


@pytest.mark.asyncio
async def test_api_key_middleware_reports_missing_required_configuration(asgi_client_factory):
    application = FastAPI()
    application.add_middleware(ApiKeyMiddleware, api_key=None, required=True)

    @application.get("/status")
    def status():
        return {"status": "ok"}

    async with asgi_client_factory(application) as client:
        response = await client.get("/status")

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "api_key_not_configured"
