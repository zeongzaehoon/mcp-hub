import redis.asyncio as aioredis
from redis.asyncio.retry import Retry
from redis.backoff import ExponentialBackoff
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError

from app.core.config import get_settings


def _connect(url: str, db: int) -> aioredis.Redis:
    # After a Redis restart every pooled connection is dead and redis-py does not reconnect by default (one failed
    # request each). Idle connections are PINGed before reuse, so the reconnect happens before a non-idempotent command
    # is sent; connection errors are retried briefly. Same settings as mcpcluster_common.redis_conn on the MCP side.
    return aioredis.from_url(
        url, db=db, decode_responses=True, health_check_interval=5,
        retry=Retry(ExponentialBackoff(cap=1, base=0.1), 3), retry_on_error=[RedisConnectionError, RedisTimeoutError],
    )


class RedisPools:
    """One client per logical db. db1 = auth/tenant, db2 = hot cache, db3 = log stream."""

    def __init__(self) -> None:
        s = get_settings()
        self.auth = _connect(s.redis_url, s.redis_db_auth)
        self.hot = _connect(s.redis_url, s.redis_db_hot)
        self.logs = _connect(s.redis_url, s.redis_db_logs)

    async def close(self) -> None:
        for c in (self.auth, self.hot, self.logs):
            await c.aclose()
