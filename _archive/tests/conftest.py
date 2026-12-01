from __future__ import annotations

import contextlib
import socket
import threading
import time
from dataclasses import replace

import httpx
import pytest
import uvicorn

from app.config import Settings
from app.main import create_app


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@contextlib.contextmanager
def running(settings: Settings):
    app = create_app(settings)
    port = free_port()
    config = uvicorn.Config(
        app, host="127.0.0.1", port=port, log_level="critical", lifespan="on", access_log=False
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not server.started:
        if time.time() > deadline:
            raise RuntimeError("server did not start")
        time.sleep(0.02)
    try:
        yield f"http://127.0.0.1:{port}", app
    finally:
        server.should_exit = True
        thread.join(timeout=10)


@pytest.fixture()
def settings(tmp_path):
    return Settings(
        db_path=str(tmp_path / "po.db"),
        webhook_log_path=str(tmp_path / "outbox.log"),
        rate_limit_per_second=0.0,          # limiter tested separately
        outbox_poll_seconds=0.05,
        outbox_backoff_base=0.02,
        outbox_max_attempts=4,
        busy_timeout_ms=15_000,
    )


@pytest.fixture()
def api(settings):
    with running(settings) as (base, app):
        with httpx.Client(base_url=base, timeout=30.0) as client:
            yield client, app


@pytest.fixture()
def make_server(settings):
    """Factory so a test can stop and restart the app on the same database."""
    @contextlib.contextmanager
    def _make(**overrides):
        s = replace(settings, **overrides)
        with running(s) as (base, app):
            with httpx.Client(base_url=base, timeout=30.0) as client:
                yield client, app

    return _make
