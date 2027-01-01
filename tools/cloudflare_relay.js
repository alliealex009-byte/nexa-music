// Cloudflare Worker: a tiny relay for the bot's YouTube Charts requests ONLY.
// Deploy: Cloudflare dashboard -> Workers -> your worker -> Edit code -> paste this -> Deploy.
// Settings -> Variables and Secrets: add a secret named PROXY_SECRET (a long random string; the SAME value goes into CF_PROXY_SECRET on the servers).
// It refuses every other site, so nobody can use it as an open proxy. It cannot carry audio downloads (YouTube ties those to the requesting IP).
export default {
  async fetch(request, env) {
    if (!env.PROXY_SECRET || request.headers.get("X-Proxy-Secret") !== env.PROXY_SECRET) return new Response("no", { status: 403 });
    const target = new URL(request.url).searchParams.get("url") || "";
    let u;
    try { u = new URL(target); } catch (e) { return new Response("bad url", { status: 400 }); }
    if (u.protocol !== "https:" || !["charts.youtube.com", "music.youtube.com"].includes(u.hostname)) return new Response("host not allowed", { status: 403 });
    const headers = new Headers();
    for (const h of ["content-type", "user-agent", "origin", "referer", "accept-language"]) { const v = request.headers.get(h); if (v) headers.set(h, v); }
    const r = await fetch(u.toString(), { method: request.method, headers, body: ["GET", "HEAD"].includes(request.method) ? undefined : await request.text() });
    return new Response(r.body, { status: r.status, headers: { "content-type": r.headers.get("content-type") || "application/json" } });
  },
};
