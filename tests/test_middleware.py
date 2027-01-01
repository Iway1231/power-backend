from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.config import SETTINGS
from app.main import create_app
from app.middleware import RateLimitMiddleware, SecurityHeadersMiddleware


def test_security_headers_are_added():
    application = FastAPI()
    application.add_middleware(SecurityHeadersMiddleware, production=True)

    @application.get("/")
    def root():
        return {"status": "ok"}

    response = TestClient(application).get("/")

    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-frame-options"] == "DENY"
    assert "max-age=31536000" in response.headers["strict-transport-security"]


def test_rate_limit_returns_429():
    application = FastAPI()
    application.add_middleware(
        RateLimitMiddleware,
        requests=1,
        window_seconds=60,
    )

    @application.get("/")
    def root():
        return {"status": "ok"}

    client = TestClient(application)
    assert client.get("/").status_code == 200

    response = client.get("/")

    assert response.status_code == 429
    assert response.json()["error"]["code"] == "rate_limit_exceeded"
    assert response.headers["retry-after"]


def test_api_key_middleware_is_disabled_without_key():
    from app.middleware import ApiKeyMiddleware

    application = FastAPI()
    application.add_middleware(ApiKeyMiddleware, api_key=None, required=False)

    @application.get("/")
    def root():
        return {"status": "ok"}

    response = TestClient(application).get("/")

    assert response.status_code == 200


def test_api_key_middleware_rejects_missing_or_invalid_key():
    from app.middleware import ApiKeyMiddleware

    application = FastAPI()
    application.add_middleware(ApiKeyMiddleware, api_key="secret", required=True)

    @application.get("/status")
    def status():
        return {"status": "ok"}

    client = TestClient(application)

    assert client.get("/status").status_code == 401
    assert client.get("/status", headers={"X-API-Key": "wrong"}).status_code == 401
    assert client.get("/status", headers={"X-API-Key": "secret"}).status_code == 200


def test_api_key_middleware_keeps_public_paths_open():
    from app.middleware import ApiKeyMiddleware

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

    response = TestClient(application).get("/health")

    assert response.status_code == 200


def test_api_key_middleware_reports_missing_required_configuration():
    from app.middleware import ApiKeyMiddleware

    application = FastAPI()
    application.add_middleware(ApiKeyMiddleware, api_key=None, required=True)

    @application.get("/status")
    def status():
        return {"status": "ok"}

    response = TestClient(application).get("/status")

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "api_key_not_configured"


def _status_codes(client, *paths):
    return [client.get(path).status_code for path in paths]


def test_unknown_paths_share_one_limit():
    settings = SETTINGS.model_copy(update={"rate_limit_requests": 2, "redis_url": None})
    client = TestClient(create_app(settings, start_background_refresh=False))

    assert _status_codes(client, "/a", "/b", "/c", "/api/v1/d") == [404, 404, 429, 429]
    # A known path keeps its own limit.
    assert _status_codes(client, "/api/v1/operators", "/operators") == [200, 200]
    assert _status_codes(client, "/api/v1/operators", "/api/v1/operators") == [200, 429]


def test_every_api_path_has_its_own_limit():
    application = create_app(SETTINGS, start_background_refresh=False)
    known = next(
        item.kwargs["known_paths"]
        for item in application.user_middleware
        if item.cls is RateLimitMiddleware
    )

    assert set(application.openapi()["paths"]) <= known


def test_old_hits_are_forgotten(monkeypatch):
    now = 1000.0
    monkeypatch.setattr("app.middleware.time.monotonic", lambda: now)
    limiter = RateLimitMiddleware(FastAPI(), requests=5, window_seconds=60)
    client = TestClient(limiter)

    _status_codes(client, "/a", "/b")
    now += 61
    _status_codes(client, "/c")

    assert [key.split(":")[-1] for key in limiter._hits] == ["/c"]
