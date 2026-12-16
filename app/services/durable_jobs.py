"""Single-supervisor durable asynchronous execution.

Storage calls are offloaded from the event loop. A failed database operation
stops admission/dispatch until an operator restarts the supervisor.
"""
import asyncio
import logging

from fastapi import HTTPException
from app.services.job_journal import Journal

logger = logging.getLogger(__name__)


class DurableJobManager:
    def __init__(self, execute, max_per_organization=None):
        self.execute = execute
        self.max_per_organization = max_per_organization
        self.journal = Journal()
        self.lock = asyncio.Lock()
        self.wake = asyncio.Event()
        self.loop_task = None
        self.active = None
        self.active_id = None
        self.closed = False
        self.healthy = True

    async def start(self):
        await asyncio.to_thread(self.journal.open)
        self.loop_task = asyncio.create_task(self._loop())

    async def _storage(self, method, *args, **kwargs):
        try:
            return await asyncio.to_thread(method,*args,**kwargs)
        except HTTPException:
            raise
        except Exception:
            self.healthy = False
            self.wake.set()
            logger.error("Durable job storage unavailable")
            raise HTTPException(503,"Durable job storage unavailable") from None

    async def submit(self, owner, payload, **request):
        return (await self.submit_request(owner,payload,**request))[0]

    async def submit_request(self, owner, payload, *, request_key=None, request_hash=None, usage=None):
        """Returns (snapshot, replayed); see Journal.submit_request."""
        async with self.lock:
            if self.closed or not self.healthy:
                raise HTTPException(503,"Durable job supervisor unavailable")
            result = await self._storage(self.journal.submit_request,owner,payload,self.max_per_organization,
                                         request_key=request_key,request_hash=request_hash,usage=usage)
            if not result[1]:
                self.wake.set()
            return result

    async def get(self, job_id, owner):
        return await self._storage(self.journal.get,job_id,owner)

    async def list(self, owner):
        return await self._storage(self.journal.list,owner)

    async def cancel(self, job_id, owner):
        async with self.lock:
            if not self.healthy or self.closed:
                raise HTTPException(503,"Durable job supervisor unavailable")
            result = await self._storage(self.journal.cancel,job_id,owner)
            if result["status"] == "cancelling" and self.active_id == job_id and self.active is not None and self.active.cancelling() == 0:
                self.active.cancel()
            return result

    async def _loop(self):
        while not self.closed and self.healthy:
            try:
                async with self.lock:
                    if self.closed or not self.healthy:
                        return
                    self.wake.clear()
                    claim = await self._storage(self.journal.claim)
                    if claim is not None:
                        job_id, owner, payload = claim
                        self.active_id = job_id
                        self.active = asyncio.create_task(self.execute(payload,owner))
                if claim is None:
                    try:
                        await asyncio.wait_for(self.wake.wait(),timeout=1)
                    except TimeoutError:
                        pass
                    continue
                result, error, cancelled = None, None, False
                try:
                    result = await self.active
                except asyncio.CancelledError:
                    cancelled = True
                except HTTPException as exc:
                    error = {"status_code":exc.status_code,"detail":"Optimization failed; submit again if appropriate"}
                except Exception:
                    logger.error("Durable optimization failed")
                    error = {"status_code":500,"detail":"Optimization failed"}
                async with self.lock:
                    try:
                        # Cancellation vs completion is decided by the journal
                        # transaction. History and result commit together.
                        await self._storage(self.journal.finish,job_id,result,error,cancelled)
                    finally:
                        self.active = None
                        self.active_id = None
            except HTTPException:
                self.healthy = False
                return

    async def close(self):
        async with self.lock:
            self.closed = True
            self.wake.set()
            # Drain the active solve on graceful shutdown; queued jobs survive.
        try:
            if self.loop_task is not None:
                await self.loop_task
        finally:
            await asyncio.to_thread(self.journal.close)
