"""python -m search_api            run the HTTP API (+ in-process workers)
   python -m search_api worker     run only background workers (more of them, on another machine)"""
import asyncio
import logging
import signal
import sys

from search_api import VERSION
from search_api.app import build
from search_api.config import Config
from search_api.server import Server
from search_api.worker import Worker


async def main(mode: str):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = Config()
    engine = build(cfg)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for s in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(s, stop.set)
        except NotImplementedError:
            pass
    worker = Worker(engine, cfg.workers if mode == "serve" else max(cfg.workers, 1))
    server = None
    if mode == "serve":
        server = Server(engine, cfg)
        port = await server.start()
        logging.info("nexa search api %s on %s:%s (redis=%s, providers=%s)", VERSION, cfg.host, port,
                     bool(cfg.redis_url), ",".join(engine.order))
    if mode == "worker" or cfg.workers:
        worker.start()
    await stop.wait()
    if server:
        await server.stop()
    await worker.stop()


if __name__ == "__main__":
    asyncio.run(main("worker" if sys.argv[1:] == ["worker"] else "serve"))
