import os
import sys

import pytest
import httpx

ROOT_DIR = os.path.dirname(os.path.dirname(__file__))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)


@pytest.fixture(scope="session")
def project_root():
    return ROOT_DIR


@pytest.fixture(scope="session")
def test_app():
    from app.config import SETTINGS
    from app.main import create_app

    settings = SETTINGS.model_copy(
        update={"environment": "test", "allowed_hosts": ["testserver", "localhost", "127.0.0.1"]}
    )
    return create_app(settings, start_background_refresh=False)


@pytest.fixture
def asgi_client_factory():
    def create_client(application):
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=application),
            base_url="http://testserver",
        )

    return create_client
