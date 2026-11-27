"""Periodic DB -> Redis reconciliation. DynamoDB is the source of truth:
  * every entity missing/stale in Redis gets rewritten (version-guarded);
  * Redis keys with no DB counterpart are removed (stray = potential unauthorized access)."""

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from uuid import uuid4

from app.domain.models import Company, ServerAccess
from app.infra.dynamo.keys import entity_keys
from app.infra.dynamo.repository import Repository
from app.infra.redis.projection import access_index_key, branding_key, dumps, project
from app.infra.redis.sync import RedisSync

log = logging.getLogger(__name__)
PREFIXES = ("company:", "user:", "server:", "binding:", "access:", "accessidx:", "branding:", "apikey:", "idp:")
REBUILD_KEY = "meta:rebuild"  # this run's token; gone if Redis was flushed while we were writing
_MARK_EPOCH = "if redis.call('GET', KEYS[1]) == ARGV[1] then redis.call('SET', KEYS[2], ARGV[2]) return 1 end return 0"


@dataclass
class ReconcileReport:
    checked: int = 0
    repaired: int = 0
    removed_stray: int = 0
    errors: list[str] = field(default_factory=list)


class Reconciler:
    def __init__(self, repo: Repository, sync: RedisSync):
        self.repo = repo
        self.sync = sync

    async def run_once(self) -> ReconcileReport:
        rep = ReconcileReport()
        expected: set[str] = set()
        token = uuid4().hex
        await self.sync.r.set(REBUILD_KEY, token)
        async for e in self.repo.scan_entities():
            proj = project(e)
            if proj is None:  # backend-only entity: no Redis counterpart to check
                continue
            key, _ = proj
            expected.add(key)
            rep.checked += 1
            if isinstance(e, ServerAccess):
                expected.add(access_index_key(e.company_id, e.user_id))
                await self.sync.index_access(e)  # idempotent; rebuilds the discovery index after a wipe
            if isinstance(e, Company) and e.branding:
                expected.add(branding_key(e.company_id))
                await self.sync.write_branding(e)
            try:
                if not await self.sync.is_in_sync(e):
                    if await self.sync.write(e):
                        rep.repaired += 1
                    elif not await self.sync.is_in_sync(e):
                        # Redis is newer than our snapshot: usually a change (e.g. a revocation) committed after the
                        # eventually consistent scan read it. Never push the snapshot over it; force only fresh DB truth.
                        fresh = await self.repo.get(*(entity_keys(e)[a] for a in ("PK", "SK")))
                        if fresh is None:
                            await self.sync.delete(key)
                        elif not await self.sync.write(fresh) and not await self.sync.is_in_sync(fresh):
                            k, v = project(fresh)
                            await self.sync.r.set(k, dumps(v))  # Redis ahead of the DB itself: written directly
                        rep.repaired += 1
            except Exception as ex:  # noqa: BLE001
                rep.errors.append(f"{key}: {ex}")
        async for key in self.sync.r.scan_iter(match="*", count=500):
            if key.startswith(PREFIXES) and key not in expected:
                await self.sync.delete(key)
                rep.removed_stray += 1
        # projections are complete again — unless Redis was flushed (restart) mid-run: then what we wrote is partial and
        # the outbox loop's heal rebuilds again. One atomic compare-and-set: a flush between GET and SET would mark it.
        if not await self.sync.r.eval(_MARK_EPOCH, 2, REBUILD_KEY, "meta:epoch", token, datetime.now(UTC).isoformat()):
            log.warning("reconcile: redis was flushed during the run; projection left unmarked")
        log.info("reconcile: %s", rep)
        return rep

    async def run_forever(self, interval: float) -> None:
        while True:
            try:
                await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("reconciler error")
            await asyncio.sleep(interval)
