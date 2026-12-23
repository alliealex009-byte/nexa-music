# Nexa search service

One search service for the whole bot: **cached, de-duplicated, quota-aware, with fallbacks**. Standard-library Python only
(FastAPI / redis-py / prometheus_client could not be installed where this was built, so it speaks HTTP and Redis itself;
that code is tested against a real Redis 7).

```
bot ──► search-api ──► Redis (shared cache, locks, job queue)      ┌─► JioSaavn API
           │                                                      ├─► yt-dlp (YouTube + SoundCloud)
           ├──► catalogue (SQLite, or MongoDB if MONGO_URL)        └─► YouTube Data API (only through the quota manager)
           └──► workers (pre-index popular songs, free providers only)
Prometheus ─► /metrics ─► Grafana + alerts
```

## What it does
* **Cache:** search results 6 h (a song asked 5+ times is kept 24 h), track records 48 h, failed searches 2 min, provider errors rest 30 s → 5 min (doubling).
* **One request for many:** 500 people asking the same song at once cause **one** provider call (also across several workers, through a Redis lock).
* **Provider order** (`PROVIDERS`, default `jiosaavn,yt-dlp,soundcloud,youtube`): the first good answer wins; a weak match is kept only if nobody does better. The YouTube API is last and only used while a key has quota (100 units per search; each key is limited to `YOUTUBE_DAILY_UNITS`, spread evenly, reset 08:05 UTC).
* **Never fully down:** if every provider fails, songs seen before are answered from the catalogue.
* **Background work never spends YouTube quota.**

## API
`GET /v1/search?q=&limit=&provider=` → `{success, provider, cached, results:[{track_id,title,artist,duration,url,thumbnail,provider,provider_id,source,full_title}]}`
`GET /v1/track/<id>` (record with `providers`, `last_verified`, `stale`) · `GET /v1/status` · `POST /v1/prewarm {"queries":[...]}` · `POST /v1/report {"sessions":N}` · `GET /metrics` · `GET /healthz`.
Auth: `X-API-Key: <one of API_KEYS>` or `Authorization: Bearer`. Rate limit per key (`RATE_PER_MINUTE`, `RATE_BURST`).

## Install (same VPS as the bot)
1. Create `.env.search` next to `docker-compose.yml`:
   ```
   SEARCH_API_KEYS=<long random string>
   YOUTUBE_API_KEYS=key1,key2        # optional
   GRAFANA_PASSWORD=<something>
   ```
2. `sudo docker compose -f docker-compose.yml -f search_api/deploy/docker-compose.search.yml --env-file .env.search up -d --build`
   (add `--profile monitoring` for Prometheus + Grafana, `--profile workers` for extra workers).
3. Check it: `sudo docker compose exec search-api python -m search_api.selfcheck`
4. In the bot's DM (owner): `/searchapi set http://search-api:8090 <the key>` — `/searchapi` shows its status. If the service is down the bot silently uses its old search path.
5. Backups: cron `0 3 * * * /path/search_api/deploy/backup.sh /path/backups 14`.

## Growing (capacity stages)
| Stage | Setup | Notes |
|---|---|---|
| 1 · one VPS (now) | bot + search-api + Redis in Docker | everything above |
| 2 · busy | add `--profile workers`, Prometheus + Grafana | watch hit ratio, p95 latency, quota |
| 3 · many groups | second VPS: `search-worker` + `jiosaavn-api` pointing at the same Redis (`REDIS_URL=redis://<vps1>:6379`, firewall it!) | pre-indexing moves off the bot machine |
| 4 · big | VPS A bot(s) · B search-api (several copies behind nginx/Traefik, all sharing Redis) · C Redis (+ MongoDB catalogue) · D Prometheus/Grafana | the code already supports this: state lives in Redis/Mongo, not in the process |

## Measured (sandbox, fake providers): see `PERFORMANCE_REPORT.md`. Re-run on your VPS: `python -m search_api.loadtest.run`.

## Honest limits
* The Docker files, compose, Prometheus rules and Grafana dashboard were **written but not run** (no Docker in the build sandbox). `deploy/*.yml` parse, the dashboard JSON loads.
* The MongoDB catalogue is a thin adapter that was **not run** (no MongoDB in the sandbox); SQLite is the tested default.
* Real YouTube/JioSaavn/SoundCloud responses were not exercised; their parsers follow the same API shapes the bot already uses.
* Performance numbers are from the sandbox, not your VPS.
