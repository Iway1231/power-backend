import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.middleware import RateLimitMiddleware
from app.redis_store import RedisStore


@pytest.mark.asyncio
async def test_increment_with_window_uses_redis_atomically(monkeypatch):
    store = RedisStore("redis://unused")

    class FakeClient:
        async def incr(self, key):
            assert key == "power-backend:rate:test"
            return 1

        async def expire(self, key, ttl):
            assert ttl == 60
            return True

        async def ttl(self, key):
            return 60

    async def fake_client_or_none():
        return FakeClient()

    monkeypatch.setattr(store, "_client_or_none", fake_client_or_none)

    assert await store.increment_with_window("rate:test", 60) == (1, 60)


@pytest.mark.asyncio
async def test_increment_with_window_returns_none_when_redis_unavailable(
    monkeypatch,
):
    store = RedisStore(None)

    async def fake_client_or_none():
        return None

    monkeypatch.setattr(store, "_client_or_none", fake_client_or_none)

    assert await store.increment_with_window("rate:test", 60) is None


@pytest.mark.asyncio
async def test_lock_uses_lease_and_owner_checked_release(monkeypatch):
    store = RedisStore("redis://unused")
    calls = {}

    class FakeClient:
        async def set(self, key, value, **kwargs):
            calls["set"] = (key, value, kwargs)
            return True

        async def eval(self, script, count, key, token):
            calls["eval"] = (script, count, key, token)
            return 1

    async def fake_client_or_none():
        return FakeClient()

    monkeypatch.setattr(store, "_client_or_none", fake_client_or_none)

    assert await store.acquire_lock("ocr:global", "owner", 120)
    assert calls["set"] == (
        "power-backend:ocr:global",
        "owner",
        {"nx": True, "ex": 120},
    )

    assert await store.release_lock("ocr:global", "owner")
    script, count, key, token = calls["eval"]
    assert count == 1
    assert key == "power-backend:ocr:global"
    assert token == "owner"
    assert "redis.call('get'" in script
    assert "redis.call('del'" in script


@pytest.mark.asyncio
async def test_lock_renewal_checks_owner(monkeypatch):
    store = RedisStore("redis://unused")
    calls = {}

    class FakeClient:
        async def eval(self, script, count, key, token, lease):
            calls["eval"] = (script, count, key, token, lease)
            return 1

    async def fake_client_or_none():
        return FakeClient()

    monkeypatch.setattr(store, "_client_or_none", fake_client_or_none)

    assert await store.renew_lock("ocr:global", "owner", 300)
    script, count, key, token, lease = calls["eval"]
    assert count == 1
    assert key == "power-backend:ocr:global"
    assert token == "owner"
    assert lease == "300"
    assert "redis.call('get'" in script
    assert "redis.call('expire'" in script


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stored_token, expected", [("owner", True), ("other", False), (None, False)]
)
async def test_is_lock_owner_returns_expected_result(monkeypatch, stored_token, expected):
    store = RedisStore("redis://unused")

    class FakeClient:
        async def eval(self, script, count, key, token):
            assert script == "return redis.call('get', KEYS[1]) == ARGV[1] and 1 or 0"
            assert count == 1
            assert key == "power-backend:ocr:global"
            assert token == "owner"
            return int(stored_token == token)

    async def fake_client_or_none():
        return FakeClient()

    monkeypatch.setattr(store, "_client_or_none", fake_client_or_none)

    assert await store.is_lock_owner("ocr:global", "owner") is expected


@pytest.mark.asyncio
async def test_is_lock_owner_returns_none_when_redis_is_unavailable(monkeypatch):
    store = RedisStore("redis://unused")

    async def unavailable_client():
        return None

    monkeypatch.setattr(store, "_client_or_none", unavailable_client)

    assert await store.is_lock_owner("ocr:global", "owner") is None


@pytest.mark.asyncio
async def test_is_lock_owner_returns_none_on_redis_error(monkeypatch):
    store = RedisStore("redis://unused")

    class FailingClient:
        async def eval(self, *_args):
            raise RuntimeError("redis unavailable")

    async def failing_client():
        return FailingClient()

    monkeypatch.setattr(store, "_client_or_none", failing_client)

    assert await store.is_lock_owner("ocr:global", "owner") is None


def test_rate_limit_falls_back_when_redis_unavailable(monkeypatch):
    async def unavailable_increment(self, *args, **kwargs):
        return None

    monkeypatch.setattr(
        RedisStore,
        "increment_with_window",
        unavailable_increment,
    )

    application = FastAPI()
    application.add_middleware(
        RateLimitMiddleware,
        requests=1,
        window_seconds=60,
    )

    @application.get("/")
    def root():
        return {"status": "ok"}

    with TestClient(application) as client:
        response_one = client.get("/")
        response_two = client.get("/")

        assert response_one.status_code == 200
        assert response_two.status_code == 429
        assert response_two.json()["error"]["code"] == "rate_limit_exceeded"
