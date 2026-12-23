"""Background workers: take jobs (pre-indexing popular songs) from the queue and run them through the engine."""
import asyncio
import logging

log = logging.getLogger("search_api.worker")


class Worker:
    def __init__(self, engine, count: int = 1, pause: float = 0.3):
        self.engine, self.count, self.pause = engine, count, pause
        self.tasks: list[asyncio.Task] = []
        self.done = 0
        self.restarts = 0

    def start(self):
        for i in range(self.count):
            self.tasks.append(asyncio.ensure_future(self._supervise(i)))

    async def _supervise(self, n: int):
        """A worker that crashes is started again (worker recovery)."""
        while True:
            try:
                await self._loop()
                return
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                self.restarts += 1
                self.engine.m.inc("nexa_worker_restarts_total")
                log.exception("worker %s crashed, restarting", n)
                await asyncio.sleep(1)

    async def _loop(self):
        jobs = self.engine.jobs
        while True:
            await jobs.depth()
            job = await jobs.pop(2)
            if not job:
                continue
            try:
                await asyncio.wait_for(self.engine.run_job(job), 60)
                self.done += 1
                self.engine.m.inc("nexa_jobs_total", {"outcome": "ok"})
            except Exception:  # noqa: BLE001
                self.engine.m.inc("nexa_jobs_total", {"outcome": "error"})
            await asyncio.sleep(self.pause)  # background work goes gently

    async def stop(self):
        for t in self.tasks:
            t.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
