"""Shared Redis clients survive their connection being dropped (what a Redis restart does to every pooled connection)."""

import os

import pytest
import redis.asyncio as aioredis

from mcpcluster_common.redis_conn import connect

URL = os.environ.get("TEST_REDIS_URL", "redis://localhost:6379")
DB = 14


async def test_reconnects_after_the_server_drops_the_connection():
    r = connect(URL, DB)
    try:
        await r.ping()
    except Exception:  # noqa: BLE001
        pytest.skip("redis not reachable")
    admin = aioredis.from_url(URL, db=DB, decode_responses=True)
    try:
        await r.delete("redis_conn:n")
        assert await r.incr("redis_conn:n") == 1
        assert await admin.client_kill_filter(_type="normal", skipme=True) >= 1  # drop r's pooled connection
        assert await r.incr("redis_conn:n") == 2  # reconnected, executed exactly once
    finally:
        await admin.delete("redis_conn:n")
        await admin.aclose()
        await r.aclose()
