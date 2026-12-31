# Cloudflare Reverse Proxy Worker (Hide VPS IP)

Deploy this Worker on Cloudflare's free tier (100,000 requests/day per account) so your VPS IP is never directly exposed when scraping YouTube Charts (`charts.youtube.com`), YouTube Music (`music.youtube.com`), or YouTube search.

## Quick Deploy (2 minutes)

1. Open [Cloudflare Dashboard](https://dash.cloudflare.com/) → **Workers & Pages** → **Create Worker** → paste `worker.js` → **Deploy**.
   - Or via CLI:
     ```bash
     cd cloudflare
     npx wrangler secret put PROXY_SECRET
     npx wrangler deploy
     ```
2. (Optional) Under Worker **Settings → Variables and Secrets**, add `PROXY_SECRET` with a random string.
3. Add your worker URL(s) to `.env` on your VPS (you can add multiple comma-separated workers for rotation):
   ```env
   HIDE_VPS_IP=true
   CF_PROXY_URLS=https://nexa-yt-proxy.yourname.workers.dev
   CF_PROXY_SECRET=your-secret-here
   YTDLP_USE_PROXY=true
   ```
4. Add your rotational proxies (SOCKS5/HTTP) and multiple YouTube cookies in the bot's Owner Panel (`🧦 Proxies` and `🍪 Cookies`) or `SCRAPE_PROXIES` in `.env`.
