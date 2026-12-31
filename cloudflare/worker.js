/**
 * Nexa Music - Cloudflare Worker Reverse Proxy for YouTube / YouTube Music / YouTube Charts scraping.
 *
 * Hides your VPS origin IP behind Cloudflare's edge network.
 * Deploy 1 or multiple workers (on different subdomains/accounts) and put their URLs in:
 *   CF_PROXY_URLS=https://yt-proxy-1.yourname.workers.dev,https://yt-proxy-2.yourname.workers.dev
 *   CF_PROXY_SECRET=your-random-secret
 */

const ALLOWED_HOSTS = new Set([
  "charts.youtube.com",
  "music.youtube.com",
  "www.youtube.com",
  "m.youtube.com",
  "youtube.com",
  "youtu.be",
  "i.ytimg.com",
  "yt3.ggpht.com",
]);

const FORWARD_HEADERS = [
  "user-agent",
  "accept",
  "accept-language",
  "content-type",
  "origin",
  "referer",
  "x-youtube-client-name",
  "x-youtube-client-version",
  "x-goog-visitor-id",
  "x-goog-authuser",
  "x-origin",
  "authorization",
];

export default {
  async fetch(request, env) {
    const reqUrl = new URL(request.url);

    // Health check
    if (reqUrl.pathname === "/health") {
      return new Response(JSON.stringify({ ok: true, service: "nexa-cf-proxy" }), {
        status: 200,
        headers: { "content-type": "application/json" },
      });
    }

    // Optional shared secret check so strangers cannot abuse your worker
    const expectedSecret = (env && env.PROXY_SECRET) || "";
    if (expectedSecret) {
      const provided = request.headers.get("x-proxy-secret") || "";
      if (provided !== expectedSecret) {
        return new Response("Forbidden", { status: 403 });
      }
    }

    const targetRaw = reqUrl.searchParams.get("url") || "";
    if (!targetRaw) {
      return new Response("Missing ?url= parameter", { status: 400 });
    }

    let target;
    try {
      target = new URL(targetRaw);
    } catch {
      return new Response("Invalid target URL", { status: 400 });
    }

    if (target.protocol !== "https:" || !ALLOWED_HOSTS.has(target.hostname.toLowerCase())) {
      return new Response("Target host not allowed", { status: 403 });
    }

    const outHeaders = new Headers();
    for (const h of FORWARD_HEADERS) {
      const val = request.headers.get(h);
      if (val) outHeaders.set(h, val);
    }

    // Forward rotated YouTube cookies sent via X-Forward-Cookie (avoids Cloudflare stripping raw Cookie)
    const fwdCookie = request.headers.get("x-forward-cookie");
    if (fwdCookie) {
      outHeaders.set("cookie", fwdCookie);
    }

    if (!outHeaders.has("user-agent")) {
      outHeaders.set(
        "user-agent",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
      );
    }
    if (!outHeaders.has("accept-language")) {
      outHeaders.set("accept-language", "en-IN,en;q=0.9,hi;q=0.8");
    }

    const init = {
      method: request.method,
      headers: outHeaders,
      redirect: "follow",
    };

    if (request.method !== "GET" && request.method !== "HEAD") {
      init.body = await request.arrayBuffer();
    }

    try {
      const upstream = await fetch(target.toString(), init);
      const respHeaders = new Headers(upstream.headers);
      respHeaders.delete("content-encoding");
      respHeaders.delete("content-length");
      respHeaders.set("x-proxied-by", "nexa-cf-worker");
      return new Response(upstream.body, {
        status: upstream.status,
        statusText: upstream.statusText,
        headers: respHeaders,
      });
    } catch (err) {
      return new Response(`Upstream error: ${err && err.message ? err.message : String(err)}`, {
        status: 502,
      });
    }
  },
};
