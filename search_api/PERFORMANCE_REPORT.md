# Search service performance report

**What this is:** measured with the real service code (HTTP server, Redis cache, dedupe, fallbacks, key manager) on the sandbox machine,
against FAKE providers with realistic delays (JioSaavn 150 ms, yt-dlp 400 ms). It shows how the *service* behaves; it says nothing about
YouTube/JioSaavn speed. Run `python -m search_api.loadtest.run` on your VPS to get your own numbers.

Redis: real redis-server 7. Clients, server and fake providers share one Python process, so these numbers are conservative.

| Scenario | n | ok | failed | cached | wall_s | rps | p50_ms | p95_ms | p99_ms | max_ms | notes |
|---|---|---|---|---|---|---|---|---|---|---|---|
| 100 simultaneous searches (all new) | 100 | 100 | 0 | 0 | 0.38 | 260 | 293 | 373 | 381 | 381 |  |
| 500 simultaneous searches (all new) | 500 | 500 | 0 | 0 | 1.46 | 342 | 924 | 1390 | 1430 | 1438 |  |
| 1,000 repeated requests (20 popular songs) | 1000 | 1000 | 0 | 1000 | 0.53 | 1897 | 378 | 475 | 485 | 487 |  |
| 500 identical simultaneous searches (dedupe) | 500 | 500 | 0 | 499 | 0.45 | 1101 | 415 | 420 | 420 | 420 | provider_calls=1 |
| Provider outage (100 searches, main down) | 100 | 100 | 0 | 0 | 0.83 | 121 | 711 | 813 | 822 | 822 | served_by_fallback=100, main_failed_calls=100 |
| After the provider recovers (30 searches) | 30 | 30 | 0 | 0 | 0.24 | 126 | 205 | 234 | 237 | 237 | main_provider_back=True, main_served=1 |
| All providers down (21 searches) | 21 | 1 | 20 | 1 | 0.57 | 37 | 571 | 573 | 573 | 573 |  |
| Redis restart: while Redis is down (100 searches) | 100 | 100 | 0 | 50 | 0.22 | 460 | 129 | 205 | 212 | 212 | redis_up_during=False |
| Redis restart: after it is back (50 searches) | 50 | 50 | 0 | 0 | 0.23 | 222 | 177 | 221 | 223 | 223 | redis_up_after=True |
| YouTube quota exhaustion (100 searches) | 100 | 100 | 0 | 0 | 0.41 | 241 | 305 | 401 | 410 | 410 | youtube_calls_made=17, keys_exhausted=True, served_by_fallback=100 |

Overall: provider calls for the 1,600-request run = 600, cache hit ratio = 0.625, service memory ≈ 56 MB.
