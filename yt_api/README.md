# Our own YouTube API

A small service that finds songs and serves their audio with its **own cookies, proxies and cache**.
The bot asks it first for every YouTube song and falls back to its built-in yt-dlp if the API is down,
so the API can never stop the music. The same API can serve other bots: give each one its own key and limits.

## 1. Add it to docker-compose.yml (next to the bot)

```yaml
  yt-api:
    build:
      context: .
      dockerfile: yt_api/Dockerfile
    container_name: yt-api
    restart: unless-stopped
    environment:
      - ADMIN_TOKEN=put-a-long-random-text-here     # for the /admin endpoints (optional, the CLI below works without it)
      - CACHE_MAX_GB=5                               # songs kept on disk, oldest removed first
      - MAX_CONCURRENT=3                             # downloads at the same time
      - MAX_MINUTES=180                              # refuse longer videos
    volumes:
      - ./yt-api-data:/data
    # Only add this if OTHER servers/bots must reach it (and put HTTPS in front, e.g. a Cloudflare Tunnel):
    # ports:
    #   - "127.0.0.1:8080:8080"
```

Then: `sudo docker compose build yt-api && sudo docker compose up -d yt-api`

## 2. Cookies and proxies for the API (optional but recommended)

* Cookies: save a Netscape `cookies.txt` as `yt-api-data/cookies.txt` (use a different YouTube account than the bot's).
* Proxies: `yt-api-data/proxies.txt`, one per line (`socks5://user:pass@host:port`). They are used when YouTube blocks the server's own address.

## 3. Create keys

```
sudo docker compose exec yt-api python -m yt_api.admin add my-bot --daily 100000 --rpm 600
sudo docker compose exec yt-api python -m yt_api.admin add friend-bot --daily 300 --rpm 20
sudo docker compose exec yt-api python -m yt_api.admin list
sudo docker compose exec yt-api python -m yt_api.admin disable 2      # stop one user
sudo docker compose exec yt-api python -m yt_api.admin limits 2 --daily 500 --rpm 30
```
A key is shown **once** (only its hash is stored). One request = one search, one info or one song. Playing a song that
was just prepared is free; the per-minute limit protects the server from bursts.

## 4. Connect your bot

Owner panel → **🌐 YT API** → *Set URL* (`http://yt-api:8080` on the same server) → *Set key* → *🔍 Test*.
It is saved in the bot's database (not .env). *Remove* turns it off.

## Endpoints (for other bots)

`Authorization: Bearer KEY` (or `?key=`)

| Call | Result |
|---|---|
| `GET /health` | status, cache size (no key needed) |
| `GET /v1/search?q=...&limit=5` | `{"results":[{id,title,duration,thumbnail}]}` |
| `GET /v1/info?id=VIDEO_ID` | title, duration, thumbnail |
| `GET /v1/prepare?id=VIDEO_ID` | downloads (or finds in cache) and returns `{ok, size, url}` |
| `GET /v1/audio?id=VIDEO_ID&key=KEY` | the audio file (Range supported) — give this URL to ffmpeg |

Admin (header `X-Admin-Token`): `GET/POST /admin/keys`, `POST /admin/keys/<id>/disable|enable|limits`, `DELETE /admin/keys/<id>`, `GET /admin/stats`.

## Good to know

* The API runs on the same server, so YouTube sees the same address: it does not remove blocks by itself.
  What it gives you is one cache shared by all bots, its own cookies/proxies kept apart from the bot, and keys + limits.
* Letting other people use it costs your server's bandwidth and CPU, and streaming music for others is a bigger
  copyright / YouTube terms risk than a private bot. Keep daily limits low and share only with people you trust.
* Never expose port 8080 to the internet without HTTPS: the key travels in every request.
