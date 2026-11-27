"""Redis clients that survive a Redis restart (dev Redis keeps no data across restarts; ElastiCache fails over).
Without this every pooled connection is dead after a restart and its next command fails once (redis-py does not
reconnect by default). An idle connection is PINGed before reuse, so a reconnect happens before a non-idempotent
command (INCR, XADD) is sent; connection errors are retried a few times with a short backoff."""

import redis.asyncio as aioredis
from redis.asyncio.retry import Retry
from redis.backoff import ExponentialBackoff
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError


def connect(url: str, db: int) -> aioredis.Redis:
    return aioredis.from_url(
        url, db=db, decode_responses=True, health_check_interval=5,
        retry=Retry(ExponentialBackoff(cap=1, base=0.1), 3), retry_on_error=[RedisConnectionError, RedisTimeoutError],
    )
